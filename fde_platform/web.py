"""FDE v2 平台 Web 服务（Flask）。

提供浏览器端（CONVENTION 需求 1）：
- `/`            首页：应用组（系统）清单，按 app/ 下的一级目录展示
- `/group/<组>`  组详情：该组下的全部应用（`/group/-` 为未分组桶）
- `/app/<名>`    应用详情：服务清单 + 手工调用表单 + Agent 窗口 + MCP 信息
平台 API：
- `GET  /api/groups`                     应用组清单（组名 + 组内应用）
- `GET  /api/apps`                       应用清单（含所属组与服务数）
- `GET  /api/apps/<名>/services`         某应用的服务清单（含入参契约）
- `POST /api/apps/<名>/call/<服务>`      手工调用服务（body = 参数对象）
- `GET  /api/mcp/tools`                  全部公共服务的 MCP tool 定义
- Agent：`POST /api/apps/<名>/agent/chat` / `.../agent/reset`（应用级单 Agent）
- 平台级 Agent（跨应用，多智能体 leader）：`/api/agent2/*`（反代 agent_service）
- 对话历史：平台级走 `/api/agent2/sessions*`；应用级走 `/api/apps/<名>/agent/sessions*`
  （`GET sessions` 列表 · `POST sessions` 新建 · `GET sessions/<sid>/messages` 历史 · `DELETE sessions/<sid>` 删除）

按安全约束，本地 DEMO 只绑回环地址 127.0.0.1（由 main.py 指定 host）。
"""
import json
import logging
import os
import re
import time
import traceback
from pathlib import Path

import httpx

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    render_template_string,
    request,
    send_file,
    send_from_directory,
)

from fde import FdeError
from fde_platform import builtin_tools, integration, listsort, scanner, users, view_registry
from fde_platform.config_paths import config_path
from fde_platform.logging_config import init_logging
from fde_platform.runtime import FdePlatform

init_logging()

_PKG_DIR = Path(__file__).parent
VERSION = "v2.4.0-beta"
HOST = os.environ.get("PLATFORM_HOST", "127.0.0.1")
PORT = int(os.environ.get("PLATFORM_PORT", 4000))

# waitress 工作线程数。**每个请求占一个线程直到响应结束**，而 Agent 对话是 SSE
# 长连接（一次对话从头占到尾，几十秒到几分钟），所以 `同时进行的对话轮数` 直接等于
# 这个数——排在后面的请求不会报错，只是等。
#
# 默认 64 而不是 waitress 自带的 4：这类负载几乎全是在等 LLM / 等数据库（I/O 等待），
# 线程本身很便宜（主要是虚拟栈，实际占用很小），4 会让"第 5 个人开始转圈"来得非常早。
# 真实的墙通常不在这里，而是 LLM 的速率限制与响应速度——64 个人同时问，模型那边先
# 排队的概率更大。
#
# 再往上走（几百并发）就不是调线程能解决的了，得把浏览器协议层下沉到
# agent_service、让 nginx 直接反代 SSE、Flask 完全不碰长连接；那是 ~200 行代码搬移，
# 不是配置改动，详见 design-plus。
THREADS = max(1, int(os.environ.get("PLATFORM_THREADS", 64)))

# 平台组件状态（main.py 启动时收集写入；首页「平台运行情况」监控区读取）
COMPONENTS = []

# 部署组件探测钩子：由 main.py 注册。留成钩子而不是开机算一次，是因为
# 「Agent 编排 / Embedding / 反向代理」是**独立进程**，开机那一刻未必已经绑定端口
# （双进程启动有先后），一次性探测会把状态永久钉死成「未加载」。
DEPLOY_PROBE = None
# 运行环境信息（版本/地址/数据库/应用数，main() 启动时写入）
RUNTIME_INFO = {}

# ── 平台实例（加载一次并缓存）──────────────────────────────
platform = FdePlatform()
platform.load_all()
users.migrate_grant_app_names(platform)  # 历史授权短名 → 组限定名 qualname（幂等）

app = Flask(__name__, template_folder=str(_PKG_DIR / "templates"))
app.config["TEMPLATES_AUTO_RELOAD"] = True  # 开发便利：模板改动即时生效，无需重启（生产可关闭）

# 会话签名密钥 —— 优先 env SECRET_KEY；否则从文件恢复；再否自动生成并持久化（防开源回退值泄露）
# 会话签名密钥也属于 `config/` ⇒ 测试隔离时应当用副本（认 `FDE_CONFIG_ROOT`，见 `config_paths.py`）。
# ⚠ 这里是**import 期解析一次**（与"调用时解析"的其它模块不同）：密钥只在启动时读一次，
# 而测试起的平台子进程**从启动就带着环境变量** ⇒ 够用；import 之后才改环境变量的场景不存在。
_SECRET_PATH = config_path(".secret_key")
_secret = os.environ.get("SECRET_KEY", "").strip()
if _secret:
    app.secret_key = _secret
elif _SECRET_PATH.is_file():
    app.secret_key = _SECRET_PATH.read_text(encoding="utf-8").strip()
else:
    import secrets
    app.secret_key = secrets.token_hex(32)
    _SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    _SECRET_PATH.write_text(app.secret_key, encoding="utf-8")

# 未分组应用在 URL 里的占位键（直接放在 app/ 下、不属于任何组目录的应用）
UNGROUPED_KEY = "-"
UNGROUPED_LABEL = "未分组"


def _coerce(params: dict, schema: list[dict]) -> dict:
    """按服务入参契约把表单字符串值转为声明类型（int/float/bool…）。

    未知的键忽略；可选参数留空则省略（用默认值）。
    """
    pmap = {p["name"]: p for p in schema}
    out = {}
    for key, value in params.items():
        p = pmap.get(key)
        if p is None:
            continue
        if value is None or value == "":
            if not p["required"]:
                continue  # 省略 → 走默认值
            value = ""
        jt = p["json_type"]
        try:
            if jt == "integer":
                value = int(value)
            elif jt == "number":
                value = float(value)
            elif jt == "boolean":
                if isinstance(value, str):
                    value = value.strip().lower() in ("1", "true", "yes", "on")
                else:
                    value = bool(value)
            elif jt == "string":
                # JSON body 原生 dict/list 透传不 str()——无类型注解参数归一 string，
                # 强转 str() 会腐蚀 list/dict 报文（如 product.sync payload）；表单字符串客户端仍走转换
                if not isinstance(value, (dict, list)):
                    value = str(value)
            # array / object：按 JSON 原样透传
        except (ValueError, TypeError):
            pass  # 转不动就原样传，交给服务自身校验报错
        out[key] = value
    return out


def build_app_summary() -> list[dict]:
    """应用清单（名称、所属组、聚合根类、可见服务数与服务名）。

    按当前会话用户的**服务级授权**自过滤：admin / 未登录见全部；
    普通用户只见有授权的应用，且每个应用只列被授权的服务。
    """
    summaries = []
    for name in users.visible_app_names(platform.app_names()):
        handle = platform.handle(name)
        all_svcs = platform.services(name)
        visible = set(users.visible_service_names(name, [s["name"] for s in all_svcs]))
        svc_names = [s["name"] for s in all_svcs if s["name"] in visible]
        summaries.append(
            {
                "name": name,
                "group": handle.group,
                "class": handle.cls.__name__,
                "service_count": len(svc_names),
                "services": svc_names,
            }
        )
    return summaries


def build_group_summary() -> list[dict]:
    """应用组清单（按 app/ 一级目录；组不是新实体，纯目录呈现）。

    每组含当前用户可见的应用名列表；无任何可见应用的组不呈现。
    未分组应用（直接放 app/ 下）汇入 key="-" 的「未分组」桶，列在最后。
    """
    visible = set(users.visible_app_names(platform.app_names()))
    cards = []
    for g in platform.groups():
        apps = [n for n in platform.apps_in_group(g) if n in visible]
        if apps:
            cards.append({"key": g, "name": g, "apps": apps,
                          "app_count": len(apps), "ungrouped": False})
    ungrouped = [n for n in platform.apps_in_group(None) if n in visible]
    if ungrouped:
        cards.append({"key": UNGROUPED_KEY, "name": UNGROUPED_LABEL, "apps": ungrouped,
                      "app_count": len(ungrouped), "ungrouped": True})
    return cards


def _render_markdown(text: str) -> str:
    """把 README 渲染为 HTML；未安装 markdown 库时返回空串（模板退回等宽 <pre>）。"""
    if not text or not text.strip():
        return ""
    try:
        import markdown as _md

        return _md.markdown(text, extensions=["tables", "fenced_code"])
    except ImportError:
        return ""


# ══════════════════════════════════════════════════════════
# 前端页面
# ══════════════════════════════════════════════════════════


_SCAN_CACHE = {"t": 0.0, "v": None}


def _get_scan(refresh=False):
    """跨应用调用扫描结果缓存（首页 KPI/扫描明细常驻需要；60s TTL，/api/scan 强制刷新）。"""
    now = time.monotonic()
    if refresh or _SCAN_CACHE["v"] is None or now - _SCAN_CACHE["t"] > 60:
        _SCAN_CACHE["v"] = scanner.scan_report(platform)
        _SCAN_CACHE["t"] = now
    return _SCAN_CACHE["v"]


def _app_display_names() -> dict:
    """{应用短名: 显示名}——取自视图注册表菜单名，供首页可达清单芯片显示。"""
    reg = view_registry.registry()
    return {p["key"]: p["name"] for m in reg["modules"] for p in m["pages"]}


@app.route("/")
def index():
    groups = build_group_summary()
    scan = _get_scan()
    return render_template(
        "index.html",
        groups=groups,
        total_apps=sum(g["app_count"] for g in groups),
        port=PORT,
        scan=scan,
        app_names=_app_display_names(),
        components=COMPONENTS + (DEPLOY_PROBE() if DEPLOY_PROBE else []),
        runtime_info=RUNTIME_INFO,
    )


@app.route("/group/<group_key>")
def group_detail(group_key):
    """组详情页：列出该组下当前用户可见的全部应用。"""
    if group_key == UNGROUPED_KEY:
        group, label = None, UNGROUPED_LABEL
    else:
        if group_key not in platform.groups():
            return render_template("error.html", message=f"应用组不存在：{group_key}"), 404
        group, label = group_key, group_key
    visible = set(users.visible_app_names(platform.apps_in_group(group)))
    return render_template(
        "group.html",
        group_key=group_key,
        group_name=label,
        apps=build_app_summary_for(sorted(visible)),
    )


def build_app_summary_for(names: list[str]) -> list[dict]:
    """build_app_summary 的指定子集版（组详情页用，复用同一可见性过滤逻辑）。"""
    return [s for s in build_app_summary() if s["name"] in set(names)]


@app.route("/app/<path:app_name>")
def app_detail(app_name):
    if app_name not in platform.app_names():
        return render_template("error.html", message=f"应用不存在：{app_name}"), 404
    handle = platform.handle(app_name)
    all_svcs = platform.services(app_name)
    visible = set(users.visible_service_names(app_name, [s["name"] for s in all_svcs]))
    services = [s for s in all_svcs if s["name"] in visible]
    # MCP 工具：聚合服务按授权过滤；平台内置文件工具只要有应用可见性即保留
    tools = [
        t for t in platform.all_mcp_tools()
        if t["_meta"]["app"] == app_name
        and (builtin_tools.is_builtin_service(t["_meta"]["service"]) or t["_meta"]["service"] in visible)
    ]
    readme = platform.readme(app_name)
    folder = handle.folder
    import_files = builtin_tools.list_files(folder, builtin_tools.IMPORT_DIR)["files"]
    export_files = builtin_tools.list_files(folder, builtin_tools.EXPORT_DIR)["files"]
    return render_template(
        "app_detail.html",
        app_name=app_name,
        group=handle.group,  # 所属组（None=未分组），用于面包屑返回组页
        class_name=handle.cls.__name__,
        services=services,
        tools=tools,
        readme=readme,
        readme_html=_render_markdown(readme),
        import_files=import_files,
        export_files=export_files,
        mcp_command="python -m fde_platform.mcp_server --user <用户名>",
    )


# ══════════════════════════════════════════════════════════
# 前端视图（view/ 通用同源静态托管）
#   模块 = view/ 下含 index.html 的目录（如 view/crm/），由 design-plus/
#   VIEW_CONVENTION.md（技能 fde-view-gen）按统一范式生成；view/lib/ 为跨模块公共基座
#   （api.js / shell.js / 设计系统），view/pages/ 为平台公共页（Agent），
#   二者无 index.html、不进模块清单，但同样按需静态放行。
#   同源 → 无需 CORS、会话 Cookie 天然携带；/view/ 不在鉴权白名单，
#   未登录访问页面自动重定向 /login（fetch 则收 401 由前端自处理）。
# ══════════════════════════════════════════════════════════

_VIEW_DIR = Path(__file__).resolve().parents[1] / "view"
_APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _view_modules() -> list:
    """有视图页面的组（组 = app/ 一级目录；页面来自 app/<组>/<应用>/view.js 与
    view/<组>/<页>.js，由 view_registry 扫描合并）。"""
    return view_registry.viewable_groups()


@app.route("/view/")
def view_index():
    """视图模块清单页。"""
    return render_template_string(
        """{% extends "base.html" %}
{% block title %}前端视图 · FDE 平台{% endblock %}
{% block content %}
  <div class="section-title">前端视图模块（{{ modules|length }}）</div>
  <div class="group-grid">
  {% for m in modules %}
    <div class="card group-card reveal">
      <h3><a href="/view/{{ m }}/">/view/{{ m }}/</a></h3>
      <div class="muted">应用模块「{{ m }}」工作台</div>
    </div>
  {% else %}
    <div class="card muted">尚无任何视图模块。</div>
  {% endfor %}
  </div>
{% endblock %}""",
        modules=_view_modules(),
    )


@app.route("/view/<module>")
def view_module_root(module):
    return redirect(f"/view/{module}/")


@app.route("/view/<module>/")
@app.route("/view/<module>/<path:filename>")
def view_module(module, filename="index.html"):
    if module.startswith((".", "_")):
        return render_template("error.html", message=f"视图模块不存在：{module}"), 404
    # 组根（请求 index.html）：该组只要有视图页面（app/<组>/<应用>/view.js 或
    # view/<组>/<页>.js）就渲染平台通用壳 view_shell.html——壳经 /api/view_boot 拿清单、
    # 动态 import() 各页工厂装配菜单。组可无 view/<组>/ 目录（纯应用页组），故不查文件系统。
    if filename == "index.html":
        if view_registry.boot_manifest(module) is None:
            return render_template("error.html", message=f"视图模块不存在：{module}"), 404
        return render_template("view_shell.html", module=module)
    # 子文件：静态放行 view/<module>/<filename>（公共层 lib/ · pages/ · 组级页 dashboard.js 等）。
    # 应用页不在这里——它们经 /app/<名>/view.{js,html} 写死端点 serve（见下）。
    target = _VIEW_DIR / module
    if not target.is_dir():
        return render_template("error.html", message=f"视图模块不存在：{module}"), 404
    return send_from_directory(str(target), filename)


def _serve_app_view(app_name, fname, mime):
    """serve 应用前端文件（仅写死文件名 view.js / view.html）。

    安全要点：文件名是常量（非用户可控），目录经 platform.handle 校验应用存在后取得，
    故绝无目录穿越；同目录的 <应用>.py / .db / resource/ 永远不会被本端点 expose。"""
    if app_name not in platform.app_names():
        return render_template("error.html", message=f"应用不存在：{app_name}"), 404
    path = platform.handle(app_name).folder / fname
    if not path.is_file():
        return render_template("error.html", message=f"该应用无前端视图（缺 {fname}）"), 404
    return send_file(str(path), mimetype=mime)


@app.route("/app/<path:app_name>/view.js")
def app_view_js(app_name):
    """应用前端页面（ES Module；MIME 必须为 JS，否则动态 import 被浏览器拒）。"""
    return _serve_app_view(app_name, "view.js", "text/javascript")


@app.route("/app/<path:app_name>/view.html")
def app_view_html(app_name):
    """应用前端模板片段（页面经 import.meta.url 相对自身抓取）。"""
    return _serve_app_view(app_name, "view.html", "text/html")


def _serve_group_view(group, page, ext, mime):
    """serve 组级聚合页前端文件（app/<组>/<页>.{js,html}，松散文件，无对应后端应用）。

    安全要点：group/page 均为单段路径（路由转换器不含 /），文件名 = f"{page}.{ext}"
    常量拼接，故绝无目录穿越；同组应用子目录里的 .py/.db 不会被本端点触及。"""
    if group.startswith((".", "_")) or page.startswith((".", "_")):
        return render_template("error.html", message="页面不存在"), 404
    path = _APP_DIR / group / f"{page}.{ext}"
    if not path.is_file():
        return render_template("error.html", message=f"页面不存在：{group}/{page}.{ext}"), 404
    return send_file(str(path), mimetype=mime)


@app.route("/app/<group>/<page>.js")
def group_view_js(group, page):
    """组级聚合页 JS（ES Module；MIME 必须为 JS，否则动态 import 被浏览器拒）。"""
    return _serve_group_view(group, page, "js", "text/javascript")


@app.route("/app/<group>/<page>.html")
def group_view_html(group, page):
    """组级聚合页模板片段。"""
    return _serve_group_view(group, page, "html", "text/html")


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(str(_VIEW_DIR / "lib"), "icon.svg",
                               mimetype="image/svg+xml")


# ══════════════════════════════════════════════════════════
# 平台 API
# ══════════════════════════════════════════════════════════


@app.route("/api/me")
def api_me():
    """当前登录用户（前端渲染用户条 / 判定管理员入口用）。"""
    u = users.session_user()
    if not u:
        return jsonify({"status": "error", "message": "未登录"}), 401
    return jsonify({"status": "ok", "data": {
        "username": u["username"], "role": u["role"],
        "role_label": u["role_label"], "is_admin": bool(u["is_admin"]),
        "user_no": u["user_no"], "department_no": u["department_no"],
    }})


@app.route("/api/view_registry")
def api_view_registry():
    """前端页面注册表（管理页授权 UI 的选项来源）：扫描 view/ 动态生成，
    含每页派生服务集。仅管理员。"""
    u = users.session_user()
    if not u:
        return jsonify({"status": "error", "message": "未登录"}), 401
    if not u["is_admin"]:
        return jsonify({"status": "error", "message": "视图注册表仅限管理员"}), 403
    return jsonify({"status": "ok", "data": view_registry.registry()})


@app.route("/api/view_registry/rescan", methods=["POST"])
def api_view_registry_rescan():
    """手动刷新页面注册表缓存（管理页「重新扫描」按钮）。仅管理员。"""
    u = users.session_user()
    if not u:
        return jsonify({"status": "error", "message": "未登录"}), 401
    if not u["is_admin"]:
        return jsonify({"status": "error", "message": "视图注册表仅限管理员"}), 403
    view_registry.invalidate()
    return jsonify({"status": "ok", "data": view_registry.registry()})


@app.route("/api/my_pages")
def api_my_pages():
    """当前用户的前端页面授权集（shell 菜单渲染源）。
    admin → is_admin=true（shell 全通）；否则为角色页面授权。"""
    u = users.session_user()
    if not u:
        return jsonify({"status": "error", "message": "未登录"}), 401
    if u["is_admin"]:
        return jsonify({"status": "ok", "data": {"is_admin": True, "pages": []}})
    return jsonify({"status": "ok", "data": {
        "is_admin": False, "pages": users.get_user_page_grants(u["id"])}})


@app.route("/api/prefs/<path:key>", methods=["GET"])
def api_pref_get(key):
    """读当前登录用户的偏好（JSON），如列表自定义显示列。不存在返回 null。"""
    u = users.session_user()
    if not u:
        return jsonify({"status": "error", "message": "未登录"}), 401
    return jsonify({"status": "ok", "data": users.get_pref(u["id"], key)})


@app.route("/api/prefs/<path:key>", methods=["POST", "PUT"])
def api_pref_set(key):
    """写当前登录用户的偏好（body.value 任意 JSON）。per-user 持久化，跟账号走。"""
    u = users.session_user()
    if not u:
        return jsonify({"status": "error", "message": "未登录"}), 401
    body = request.get_json(silent=True) or {}
    users.set_pref(u["id"], key, body.get("value"))
    return jsonify({"status": "ok"})


@app.route("/api/view_boot")
def api_view_boot():
    """某业务模块的壳启动清单（通用壳 bootShell 的装配源）：
    {brand(约定推导), pages(按 PAGE_META.order 升序，含动态 import 的 url)}。
    任意登录用户可取（菜单的授权过滤在 shell 端按 /api/my_pages 另行收口）。"""
    module = request.args.get("module", "")
    man = view_registry.boot_manifest(module)
    if man is None:
        return jsonify({"status": "error", "message": f"未知视图模块：{module}"}), 404
    return jsonify({"status": "ok", "data": man})


@app.route("/api/groups")
def api_groups():
    """应用组清单（组名 + 组内可见应用；未分组桶 key 为 "-"）。"""
    return jsonify({"status": "ok", "data": build_group_summary()})


@app.route("/api/apps")
def api_apps():
    return jsonify({"status": "ok", "data": build_app_summary()})


@app.route("/api/apps/<path:app_name>/services")
def api_services(app_name):
    if app_name not in platform.app_names():
        return jsonify({"status": "error", "message": f"应用不存在：{app_name}"}), 404
    all_svcs = platform.services(app_name)
    visible = set(users.visible_service_names(app_name, [s["name"] for s in all_svcs]))
    return jsonify({"status": "ok", "data": [s for s in all_svcs if s["name"] in visible]})


@app.route("/api/apps/<path:app_name>/call/<service>", methods=["POST"])
def api_call(app_name, service):
    """手工调用服务。请求体即参数对象（JSON）。"""
    if app_name not in platform.app_names():
        return jsonify({"status": "error", "message": f"应用不存在：{app_name}"}), 404

    svc = next((s for s in platform.services(app_name) if s["name"] == service), None)
    if svc is None:
        return jsonify({"status": "error", "message": f"应用 {app_name} 无此服务：{service}"}), 404

    raw = request.get_json(silent=True) or {}
    raw.pop("context", None)  # 丢弃客户端伪造的身份（§4.1 防伪造）

    # 平台级 list 排序（fde_platform/listsort.py）：sort_by/sort_dir 为平台保留参数，
    # 先行弹出、不透传应用；拦截后剥分页取全量 → 平台排序 → 按请求分页切片。
    list_sort = None
    if service == "list" and listsort.wants_sort(raw):
        sort_by, sort_dir = listsort.pop_sort(raw)
        req_page, req_size = listsort.pop_paging(raw)
        list_sort = (sort_by, sort_dir, req_page, req_size)

    params = _coerce(raw, svc["parameters"])

    try:
        # 身份来自登录态（无会话则 None → 平台默认身份）；客户端无法伪造（§4.1）
        result = platform.call(app_name, service, ctx=users.current_caller_ctx(), **params)
        if list_sort is not None:
            result = listsort.apply(result, *list_sort)
        return jsonify({"status": "ok", "data": result})
    except FdeError as e:
        return jsonify({"status": "error", "kind": "business", "message": str(e)})
    except TypeError as e:
        return jsonify(
            {"status": "error", "kind": "params", "message": f"参数错误：{e}"}
        )
    except Exception as e:
        traceback.print_exc()  # 系统异常：记全量日志，对调用方归一（§7）
        return jsonify(
            {"status": "error", "kind": "system", "message": f"系统错误：{type(e).__name__}"}
        )


@app.route("/api/mcp/tools")
def api_mcp_tools():
    """全部公共服务的 MCP tool 定义（对外 schema 去掉内部 _meta）。"""
    tools = []
    for t in platform.all_mcp_tools():
        tools.append({k: v for k, v in t.items() if k != "_meta"})
    return jsonify({"status": "ok", "data": tools})


@app.route("/api/flow-service-options")
def api_flow_service_options():
    """流程编排 call 节点的服务下拉：返回「app.service」列表（短名.服务名 + 描述，排除平台工具）。"""
    options = []
    for t in platform.all_mcp_tools():
        meta = t.get("_meta") or {}
        app_name = meta.get("app_name") or ""
        svc = meta.get("service") or ""
        if not app_name or not svc or svc.startswith("platform_"):
            continue  # 平台工具（__platform__，无 app_name）与内置文件工具（platform_*）排除，只留业务服务
        options.append({
            "service": f"{app_name}.{svc}",
            "description": t.get("description") or "",
        })
    options.sort(key=lambda o: o["service"])
    return jsonify({"status": "ok", "data": options})


@app.route("/api/scan")
def api_scan():
    """静态调用扫描报告（校验 self.fde.call 目标，CONVENTION §10.8）。同步刷新首页缓存。"""
    return jsonify({"status": "ok", "data": _get_scan(refresh=True)})


# ══════════════════════════════════════════════════════════
# 平台 API — 资源文件（import-file 上传区 / export-file 产出区）
# ══════════════════════════════════════════════════════════


@app.route("/api/apps/<path:app_name>/files")
def api_list_files(app_name):
    """列出应用 resource 目录下的文件。Query: directory=import-file(默认)|export-file。"""
    if app_name not in platform.app_names():
        return jsonify({"status": "error", "message": f"应用不存在：{app_name}"}), 404
    try:
        data = builtin_tools.list_files(
            platform.handle(app_name).folder,
            request.args.get("directory", builtin_tools.IMPORT_DIR),
        )
    except FdeError as e:
        return jsonify({"status": "error", "message": str(e)})
    return jsonify({"status": "ok", "data": data})


@app.route("/api/apps/<path:app_name>/files", methods=["POST"])
def api_upload_files(app_name):
    """上传文件到 import-file（人工输入区，仅接受页面上传；支持多文件）。"""
    if app_name not in platform.app_names():
        return jsonify({"status": "error", "message": f"应用不存在：{app_name}"}), 404
    uploads = request.files.getlist("files")
    if not uploads or all(not u.filename for u in uploads):
        return jsonify({"status": "error", "message": "未选择文件"})
    import_dir = platform.handle(app_name).folder / "resource" / builtin_tools.IMPORT_DIR
    import_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for fs in uploads:
        name = builtin_tools.safe_filename(fs.filename)
        if not name:
            return jsonify({"status": "error", "message": f"非法文件名：{fs.filename}"})
        fs.save(str(import_dir / name))
        saved.append(name)
    return jsonify({"status": "ok", "message": f"已上传 {len(saved)} 个文件", "data": saved})


@app.route("/api/apps/<path:app_name>/files/<directory>/<path:filename>")
def api_download_file(app_name, directory, filename):
    """下载 resource 目录下的文件。"""
    if app_name not in platform.app_names():
        return jsonify({"status": "error", "message": f"应用不存在：{app_name}"}), 404
    try:
        target = builtin_tools._resolve(platform.handle(app_name).folder, directory, filename)
    except FdeError as e:
        return jsonify({"status": "error", "message": str(e)}), 404
    inline = str(request.args.get("inline", "")).lower() in ("1", "true", "yes")
    return send_file(str(target), as_attachment=not inline, download_name=target.name)


@app.route("/api/apps/<path:app_name>/files/<directory>/<path:filename>", methods=["DELETE"])
def api_delete_file(app_name, directory, filename):
    """删除 resource 目录下的文件。"""
    if app_name not in platform.app_names():
        return jsonify({"status": "error", "message": f"应用不存在：{app_name}"}), 404
    try:
        target = builtin_tools._resolve(platform.handle(app_name).folder, directory, filename)
    except FdeError as e:
        return jsonify({"status": "error", "message": str(e)}), 404
    try:
        target.unlink()
    except OSError as e:
        return jsonify({"status": "error", "message": f"删除失败：{e}"})
    return jsonify({"status": "ok", "message": f"已删除：{target.name}"})


# ── 多智能体 agent_service 反代 ─────────────────────────
# AgentScope agent_service（独立 FastAPI，:4100）作为多智能体编排层，
# FDE Flask 反代其 REST/SSE 端点并桥接身份（登录态 → X-User-ID）。
# 鉴权由 auth.gate（/api/* 需登录）兜底；agent_service 内部按 X-User-ID 隔离租户。

AGENT2_BASE = os.environ.get("AGENT_SERVICE_URL", "http://127.0.0.1:4100")


@app.route("/api/agent2/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def api_agent2_proxy(path):
    """反代 agent_service 请求；注入 X-User-ID（当前登录用户名）。"""
    u = users.session_user()
    if u is None:
        return jsonify({"status": "error", "message": "未登录"}), 401
    url = f"{AGENT2_BASE}/{path}"
    headers = {"X-User-ID": u["username"]}
    params = request.args.to_dict()
    body = request.get_json(silent=True)
    method = request.method  # 提前提取：gen() 在响应流式阶段执行，request 上下文已结束

    try:
        if path.endswith("/stream"):
            # SSE 流式：原样转发字节流（长连接，不超时）
            def gen():
                with httpx.stream(
                    method, url, headers=headers, params=params,
                    json=body, timeout=None,
                ) as r:
                    for chunk in r.iter_bytes():
                        yield chunk

            return Response(gen(), mimetype="text/event-stream")

        resp = httpx.request(
            method, url, headers=headers, params=params, json=body, timeout=120,
        )
        return Response(
            resp.content, status=resp.status_code,
            content_type=resp.headers.get("content-type", "application/json"),
        )
    except httpx.ConnectError:
        return jsonify({"status": "error",
                        "message": "agent_service 未启动（python -m fde_platform.agent_service）"}), 503


# ── agent_service 适配层（多智能体 leader，协议与前端 agent_rail / agent 页对接）────────
# 后端封装 agent_service 细节：credential/agent 初始化、chat 触发+SSE 翻译、HITL 缓存。

_AGENT2_CRED: dict[str, str] = {}              # 用户名 -> credential_id
_AGENT2_AGENTS: dict[tuple, str] = {}          # (用户名, 组) -> leader agent_id（"" = 总编排 / 首页跨组）
_AGENT2_MODEL = None
_AGENT2_PENDING = {}  # session_id -> {"reply_id": str, "tool_calls": [ToolCallBlock]}


def _leader_prompt(group: str = "") -> str:
    """leader system prompt：按应用组动态装配（角色清单 + 架构文档 + skill 库）。

    group 空 = 总编排（全部角色 + 全部架构）；非空 = 该组角色 + 该组架构。
    首行埋 <!--FDE_GROUP:<group>--> 标记，供 agent_service 工具工厂按组收窄业务工具。
    """
    from fde_platform import agent_roles, skills
    from fde_platform.agent_common import _read_arch_docs

    roles = agent_roles.leader_role_choices(group or None)
    base = (
        f"<!--FDE_GROUP:{group or '__platform__'}-->\n"
        "你是产销协同的多智能体编排 leader。你持有团队工具（TeamCreate/AgentCreate/TeamSay），"
        "遇到需要多领域协作的复杂任务时必须组建团队：先 TeamCreate 建团队，再用 AgentCreate "
        f"按 subagent_type 创建成员（可选：{roles}），"
        "用 TeamSay 给成员派活并汇总回报。简单查询可直接调用业务工具回答。"
        "遇到「业务规则/公式/字段口径」类问题，用 platform_read_app_doc 读对应应用的「应用详设」"
        "（规则按 BR 编号、字段按数据字典定位）；要确认「该调哪些工具、按什么顺序、出错怎么办」，"
        "读该应用的「README」——那是写给智能体的操作指南，**不要凭工具签名猜顺序**。"
        "（架构文档已写明哪个应用管什么，规则按 BR 编号、字段按数据字典定位），不要凭常驻架构文档猜测回答。"
        "platform_query_knowledge 仅用于查询「非结构化制度/政策文件」（企业规章制度、SOP、行业规范等自由文本），"
        "应用组的结构化业务规则不要用它。"
        "你也有定时任务工具（ScheduleCreate/ScheduleList/ScheduleDelete）：用户要求「定时/每天/每周/"
        "每隔」执行某任务时，用 ScheduleCreate 配置 cron 定时任务；description 要写全任务目标、"
        "要执行什么、结果写入哪个 export-file 文件（供用户后续查看）。"
        "定时任务的 permission_mode 默认用 dont_ask（后台无人时危险操作自动拒绝，安全兜底）；"
        "仅当用户明确表示「允许该定时任务执行写/危险操作」时，才用 permission_mode=bypass。"
    )
    # 架构文档：本组（或全部组）的聚合根划分 / 应用职责 / 跨应用调用链 / 状态机
    arch = _read_arch_docs(platform, group or None)
    arch_block = (
        "\n\n下面是本平台应用组的架构设计（聚合根划分、应用职责、跨应用调用链、状态机），"
        "跨应用编排时以它为业务依据（哪个应用管什么、谁调谁、状态如何流转）：\n"
        "<architecture>\n" + arch + "\n</architecture>"
    ) if arch else ""
    # 追加已发布 skill 库（经人工审批的巡检流程等），leader 匹配触发条件时按固定步骤执行
    # 工作纪律也带给 leader：它是派活的人，若没这条，它会把「先去刷新一下确保数据最新」
    # 当成合理步骤派给 worker（实测就是这么发生的：分析类提问触发了 refresh/decide）。
    # 技能库按**本组 ∪ 平台级**注入：技能步骤里写的是具体工具（`psc__xxx`），
    # 把别组的技能注进 prompt，只会让 agent 照着调一个不在它工具面里的工具。
    return (base + arch_block + skills.agent_prompt(group)
            + agent_roles.AGENT_DISCIPLINE)


def _agent2_headers():
    u = users.session_user()
    return {"X-User-ID": u["username"] if u else "anon"}


# 上游 stream 的读超时。**必须大于上游的心跳间隔（实测 30 秒一个裸 `:`）**。
#
# 这里踩过一个坑：一度把它设成 3 秒好让「答完了」尽快被发现，结果每次工具调用停顿
# 都会触发 ReadTimeout——而 **httpx 的 iter_lines() 在 ReadTimeout 之后无法续读**，
# 下一次 next() 直接 StopIteration，于是流被提前收掉、done 只带回前半段，
# 后台还在跑的内容只能刷新页面才看得到。
#
# 现在它只是**兜底**：正常收尾由客户端决定（前端轮询会话状态，答完就主动断开），
# 服务端这边靠 client_gone 立刻放线程；心跳行（`:`）也会顺带探一次，防止客户端异常
# 没断干净时把流永远挂着。
_QUIET_SECS = 180

# 整轮硬上限，纯兜底：会话卡死（既不在跑也不收敛）时别把 waitress 线程吊住不放。
_MAX_TURN_SECS = 1800


def _agent2_turn_finished(agent_id: str, sid: str, headers: dict) -> bool:
    """这一轮是不是真的结束了——问会话状态，而不是等墙钟。

    为什么不用固定超时当收敛信号：一轮要跑多久取决于 leader 有没有建队、worker 要多长
    时间回报、知识图谱查询有没有被 offload……是个**分布**，不是常数。180 秒是猜的，
    改成 5 秒还是猜。而 agent_service 的会话对象直接给了答案：实测跑动中
    `is_running=True / status=running`，收敛后 2 秒内转 `idle`。

    HITL 的 `awaiting_permission` 不算「结束」——那条路由事件路径处理（发
    `confirm_required` 后 return），不让这里抢先收尾。团队还有在册成员时也继续等。

    查询失败一律当「没结束」（保守：宁可多等一个探测周期，也不要把还在跑的活截断）；
    真正的兜底是调用方的 `_MAX_TURN_SECS`。
    """
    try:
        r = httpx.get(f"{AGENT2_BASE}/sessions/", params={"agent_id": agent_id},
                      headers=headers, timeout=10)
        for s in (r.json().get("sessions") or []):
            if (s.get("session") or {}).get("id") != sid:
                continue
            # **只认 `status == "idle"`**，其余一律「还没完」。
            #
            # 不能用 `is_running`：它已废弃（AgentScope 的 schema 明写 "Deprecated —
            # use status"），而且只在「worker 正持有运行租约」时为真——会话停在
            # `awaiting_permission` / `awaiting_external_result` 时它读 **False**，
            # 会被这里误判成「跑完了」，于是提前收尾：前端看着像结束、按钮恢复，
            # 而后台等结果回来还会唤醒它继续跑 → 那段结果只在历史里，刷新才看得见。
            #
            # `awaiting_external_result` 的成因（AgentScope `derive_parked_status`）：
            # 最后一条 assistant 消息上挂着 **SUBMITTED** 状态的工具调用——
            # 提交了、结果还没回，正是「后台还在执行」的形态。
            # 四种状态（running / idle / awaiting_permission / awaiting_external_result）
            # 里只有 idle 是终点。
            if s.get("status") != "idle":
                return False
            team = s.get("team")
            members = (team or {}).get("members") if isinstance(team, dict) else None
            return not members
        return True                     # 会话查不到（已删），别继续吊着
    except Exception:
        return False


def _agent2_group() -> str:
    """从请求读当前应用组（前端 agent_rail 通过 ?group= 传入）。空 = 总编排。"""
    return (request.args.get("group") or "").strip()


def _ensure_agent2(group: str = "") -> str | None:
    """确保**当前用户**的 credential + 该组的 leader agent 存在，返回 agent_id。

    幂等，缓存键是 **(用户名, 组)**。

    **为什么按用户分**：上游 agent_service 用 `X-User-ID` 做租户隔离，credential 与
    agent 都是**租户内资源**。原先 credential 只建一次全局共享、leader 按组缓存，
    于是资源建在「第一个触发者」的租户下；后来者拿着别人的 id 去建会话，上游按租户
    找不到 → **404**，前端只显示「会话创建失败」——即**除第一个用过该组的用户，其他人
    根本用不了 Agent 对话**（实测：admin 建会话 201，planner01 立刻 404）。
    """
    global _AGENT2_MODEL
    u = users.session_user()
    if u is None:
        return None
    who = u["username"]
    if who not in _AGENT2_CRED:
        from fde_platform import llm
        p = llm.load_profile("operator")
        if not p:
            return None
        headers = _agent2_headers()
        try:
            api_key = llm.decrypt_key(p["api_key_enc"])
            r = httpx.post(f"{AGENT2_BASE}/credential/", json={"data": {
                "type": "deepseek_credential", "api_key": api_key,
                "base_url": p["base_url"],
            }}, headers=headers, timeout=30)
            r.raise_for_status()
            _AGENT2_CRED[who] = r.json()["credential_id"]
            _AGENT2_MODEL = p["model"]
        except Exception:
            _AGENT2_CRED.pop(who, None)
            return None
    key = (who, group)
    if key not in _AGENT2_AGENTS:
        headers = _agent2_headers()
        name = f"leader_{group}" if group else "leader"
        want = _leader_prompt(group)
        # 优先复用已有 leader（按 name 查，查的是**本租户**内的 agent），
        # 避免进程重启后 agent_id 变化导致历史会话查不到
        try:
            r = httpx.get(f"{AGENT2_BASE}/agent/", headers=headers, timeout=30)
            r.raise_for_status()
            for a in r.json().get("agents") or []:
                data = a.get("data") or {}
                if data.get("name") == name and a.get("id"):
                    _AGENT2_AGENTS[key] = a["id"]
                    _sync_agent_prompt(a["id"], data, want, headers)
                    return _AGENT2_AGENTS[key]
        except Exception:
            pass
        # 没找到：在本租户里新建
        try:
            r = httpx.post(f"{AGENT2_BASE}/agent/", json={
                "name": name, "system_prompt": want,
            }, headers=headers, timeout=30)
            r.raise_for_status()
            _AGENT2_AGENTS[key] = r.json()["agent_id"]
        except Exception:
            return None
    return _AGENT2_AGENTS[key]


def _sync_agent_prompt(agent_id: str, data: dict, want: str, headers: dict) -> None:
    """复用的 agent 若提示词与**代码当前版本**不一致，就地 PATCH 同步过去。

    为什么需要：复用是按**名字**做的（为了保历史会话），而上游存的那份 `system_prompt`
    是「建它那一刻」的文本——于是**改了 `_leader_prompt`（角色清单 / 组级架构文档 /
    skill 库提示 / 工作纪律）对已存在的 agent 不生效**，而且没有任何提示：你会困惑
    「改了怎么没效果」。实测：改了提示词再重启平台，agent 列表还是同一个 id、内部还是旧文本。
    上游支持 `PATCH /agent/{id}`，所以在这里比对一次、不一致就同步——
    **提示词改动即刻生效，历史会话照旧**（agent_id 不变）。

    正本在**代码**：平台不提供界面编辑提示词（`/agent-admin` 没有这个入口，只有只读展示）。
    若将来加了界面编辑，需先重新定义"谁是正本"，否则这里会把手改的覆盖掉。
    """
    if (data.get("system_prompt") or "") == want:
        return
    try:
        r = httpx.patch(f"{AGENT2_BASE}/agent/{agent_id}", json={"system_prompt": want},
                        headers=headers, timeout=30)
        r.raise_for_status()
        logging.getLogger(__name__).info(
            "[agent2] 提示词已同步到当前代码版本：%s（%d 字）", data.get("name"), len(want))
    except Exception as e:
        # 同步失败不该挡住对话（继续用旧提示词），但要留痕，别让它静默
        logging.getLogger(__name__).warning(
            "[agent2] 提示词同步失败（继续用上游旧版）：%s %s", data.get("name"), e)


def _agent2_cred(group: str = "") -> str | None:
    """当前用户的 credential_id（没有就先建）。"""
    u = users.session_user()
    if u is None:
        return None
    if u["username"] not in _AGENT2_CRED and _ensure_agent2(group) is None:
        return None
    return _AGENT2_CRED.get(u["username"])


def _agent2_new_session(group: str = "") -> str | None:
    """新建 agent_service session（带 chat_model_config），返回 session_id。"""
    agent_id = _ensure_agent2(group)
    if not agent_id:
        return None
    headers = _agent2_headers()
    try:
        r = httpx.post(f"{AGENT2_BASE}/sessions/", json={
            "agent_id": agent_id,
            "name": "对话",
            "chat_model_config": {
                "type": "deepseek_credential", "credential_id": _agent2_cred(group),
                "model": _AGENT2_MODEL or "deepseek-v4-pro",
                "parameters": {},
            },
        }, headers=headers, timeout=30)
        r.raise_for_status()
        return r.json()["session_id"]
    except Exception:
        return None


@app.route("/api/agent2/chat/stream", methods=["POST"])
def api_agent2_chat_stream():
    """多智能体对话（SSE）：触发 chat + 订阅 stream，翻译成现有事件格式。"""
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    session_id = data.get("session_id", "")
    if not message:
        return jsonify({"status": "error", "message": "消息不能为空"})
    group = _agent2_group()
    agent_id = _ensure_agent2(group)
    if not agent_id:
        def _err():
            yield "data: " + json.dumps(
                {"event": "error", "data": "agent_service 未配置或未启动（python -m fde_platform.agent_service）"},
                ensure_ascii=False) + "\n\n"
        return Response(_err(), mimetype="text/event-stream")

    sid = session_id if session_id else _agent2_new_session(group)
    if sid is None:
        def _err2():
            yield "data: " + json.dumps({"event": "error", "data": "会话创建失败"}, ensure_ascii=False) + "\n\n"
        return Response(_err2(), mimetype="text/event-stream")

    # waitress 给的回调：客户端还在不在。**必须在这里取**——gen() 是在响应流式
    # 阶段执行的，那时 request 上下文已经结束（同 api_agent2_proxy 的处理）。
    #
    # 为什么需要它：waitress 一旦进入 WSGI 应用代码就唤不醒那个线程（Pylons/waitress#381），
    # 客户端关页面/断网它察觉不到，那一轮要是跑得久（建队十几分钟），线程就被白占十几分钟。
    # 有了这个回调，人一走就立刻收尾放线程。
    # 注意：默认 channel_request_lookahead=0 时 waitress 不会继续在 socket 上 select，
    # 这个回调也就没机会更新——main.py 的 serve() 里已把它开到 1。
    client_gone = request.environ.get("waitress.client_disconnected")

    headers = _agent2_headers()
    msg = {"role": "user", "name": "user",
           "content": [{"type": "text", "text": message}]}
    full_text = {"v": ""}
    pending = {"reply_id": None, "tool_calls": []}

    def _translate(evt):
        """翻译单个事件。REPLY_END 不产出（多轮合并由 gen 层处理）。"""
        t = evt.get("type")
        if t == "TEXT_BLOCK_DELTA":
            d = evt.get("delta", "") or ""
            full_text["v"] += d
            return {"event": "delta", "data": d}
        if t == "TOOL_CALL_START":
            return {"event": "tool", "data": evt.get("tool_call_name") or ""}
        if t == "REQUIRE_USER_CONFIRM":
            pending["reply_id"] = evt.get("reply_id")
            pending["tool_calls"] = evt.get("tool_calls") or []
            _AGENT2_PENDING[sid] = pending
            return {"event": "confirm_required", "data": [
                {"id": tc.get("id"), "name": tc.get("name"), "input": tc.get("input")}
                for tc in pending["tool_calls"]
            ]}
        return None

    def gen():
        try:
            # 触发 chat（异步返回 started）
            # 触发本轮。409 在这里要**重试几次**再报错：run 租约的释放与 SSE 流的
            # 关闭不是原子的，紧接上一轮发下一句时很容易撞上一个几百毫秒的窗口
            # （AgentScope `_router/_chat.py` 自己管这叫 "the old 409 race"）。
            # 用户看到的就是「刚答完就问下一句，却被回一句『上一条还在处理中』」。
            for _try in range(4):
                r = httpx.post(f"{AGENT2_BASE}/chat/", json={
                    "agent_id": agent_id, "session_id": sid, "input": msg,
                }, headers=headers, timeout=60)
                if r.status_code != 409:
                    break
                time.sleep(0.4)
            if r.status_code >= 400:
                # 409 = agent_service 的「单会话同时只跑一轮」闸门（防重复提交）。
                # 典型触发：上一轮还在跑，用户刷新了页面（前端状态清零、按钮又可点了）
                # 再发一条。这是**正确的防护**，但状态码不该原样甩给用户——
                # 「HTTP 409」既说不清原因，也看不出该怎么办（重试还是 409）。
                if r.status_code == 409:
                    hint = ("这条会话上一条还在处理中，同时只能跑一轮。"
                            "等它跑完再发，或点「＋ 新」开一条新对话——"
                            "上一条的结果不会丢，刷新页面就能看到。")
                else:
                    hint = f"HTTP {r.status_code}"
                yield "data: " + json.dumps({"event": "error", "data": hint}, ensure_ascii=False) + "\n\n"
                return
            # 订阅 stream 并翻译。**收敛判据是「会话还在不在跑」，不是墙钟**：
            #
            # 原来用「上行静默 180 秒」当收敛信号——那是个猜测，而实测上行根本不会静默
            # （agent_service 的 session stream 一直挂着），于是 180 秒永不触发，
            # **这一轮永不收尾**：前端 `await streamRequest` 不返回，发送按钮永久禁用，
            # waitress 线程被吊住。症状是「发完第一条就发不出第二条」。
            #
            # 改成：静默超过 _QUIET_SECS 就查一次会话状态（agent_service 现成给的）。
            # 实测跑动中 is_running=True/status=running，收敛后 2 秒内转 idle——
            # 这是「还有没有在跑的活」的直接回答，一轮要跑多久都不用猜（建队、知识图谱
            # offload 30~70s 都自动覆盖）。_MAX_TURN_SECS 只作纯兜底，防会话卡死吊住线程。
            deadline = time.monotonic() + _MAX_TURN_SECS
            with httpx.stream("GET", f"{AGENT2_BASE}/sessions/{sid}/stream",
                              params={"agent_id": agent_id}, headers=headers,
                              timeout=(None, _QUIET_SECS, None, None)) as up:
                lines = up.iter_lines()
                while True:
                    try:
                        line = next(lines)
                    except StopIteration:
                        break
                    except httpx.ReadTimeout:
                        # 上游静默，先看人还在不在：走了就立刻收尾放线程，
                        # 不必陪着一轮没人看的活跑完。
                        if client_gone is not None and client_gone():
                            break
                        # 人还在：问一次「还在跑吗」。还在跑就接着读（worker 可能
                        # 正在干活），跑完了就收尾。
                        if _agent2_turn_finished(agent_id, sid, headers):
                            break
                        if time.monotonic() > deadline:
                            break
                        continue
                    # 每行都查一次「人还在不在」：这个回调只是 `not channel.connected`
                    # 的属性读取（waitress/channel.py:74），没有系统调用，可以随便调。
                    # 放在这里而不是只在静默时查，是因为连续输出的那一轮上游一直不静默，
                    # 只在超时分支查的话，人走了也要等出现 3 秒空隙才发现。
                    if client_gone is not None and client_gone():
                        # 记一笔：这一轮是被「人走了」掐掉的，不是自己跑完的。
                        # 排查「某人说 agent 没回完」时，这行能立刻分清是模型问题还是
                        # 他中途关了页面；也是这套断连检测本身是否生效的直接证据。
                        print(f"[agent2] 客户端已断开，提前结束本轮 sid={sid}", flush=True)
                        break
                    if not line.startswith("data:"):
                        # 上游每 30 秒发一个裸 `:` 当心跳。把它当一次「tick」：
                        # 顺带问一次会话还在不在跑，避免客户端异常没断干净时把流挂着
                        # （正常收尾由前端主动断开，见 agent_rail.js 的状态轮询）。
                        if line.strip() == ":" and _agent2_turn_finished(agent_id, sid, headers):
                            break
                        continue
                    try:
                        evt = json.loads(line[5:].strip())
                    except Exception:
                        continue
                    translated = _translate(evt)
                    if translated:
                        yield "data: " + json.dumps(translated, ensure_ascii=False) + "\n\n"
                    if evt.get("type") == "REQUIRE_USER_CONFIRM":
                        return  # HITL 停车，等 confirm 续跑
        except httpx.ReadTimeout:
            pass  # 静默超时：leader 已收敛
        except Exception as e:
            # 带上异常类型与原文：原来只回一句「调用失败」，出了问题根本没法查
            # （连是超时、连接被拒还是别的什么都不知道）。
            print(f"[agent2] 本轮异常 sid={sid} {type(e).__name__}: {e}", flush=True)
            yield "data: " + json.dumps(
                {"event": "error", "data": f"agent_service 调用失败（{type(e).__name__}）"},
                ensure_ascii=False) + "\n\n"
        finally:
            yield "data: " + json.dumps({"event": "done", "data": full_text["v"]}, ensure_ascii=False) + "\n\n"

    return Response(gen(), mimetype="text/event-stream")


@app.route("/api/agent2/sessions", methods=["GET"])
def api_agent2_sessions():
    """列会话（翻译成现有 [{session_id, title}] 形状）。"""
    agent_id = _ensure_agent2(_agent2_group())
    if not agent_id:
        return jsonify({"status": "error", "message": "agent_service 不可用"})
    headers = _agent2_headers()
    try:
        r = httpx.get(f"{AGENT2_BASE}/sessions/", params={"agent_id": agent_id},
                      headers=headers, timeout=30)
        r.raise_for_status()
        sessions = r.json().get("sessions") or []
        out = []
        for s in sessions:
            sess = s.get("session") or {}
            item = {
                "session_id": sess.get("id"),
                "title": sess.get("name") or "对话",
                # 透出会话状态：前端靠它判断「这一轮说完了没有」——服务端会把 SSE
                # 一直挂着（上游每 30 秒一个心跳、永不 EOF），所以收尾由前端决定。
                # running / idle / awaiting_permission / awaiting_external_result。
                "status": s.get("status"),
            }
            # 提取 team 成员（worker session_id + agent_id + name），供前端订阅 worker 进度
            team = s.get("team")
            if isinstance(team, dict):
                members = []
                for m in (team.get("members") or []):
                    agent = m.get("agent") or {}
                    members.append({
                        "name": (agent.get("data") or {}).get("name") or "worker",
                        "agent_id": agent.get("id"),
                        "session_id": m.get("session_id"),
                    })
                if members:
                    item["team"] = {"members": members}
            out.append(item)
        return jsonify({"status": "ok", "data": out})
    except Exception:
        return jsonify({"status": "error", "message": "agent_service 不可用"})


@app.route("/api/agent2/sessions", methods=["POST"])
def api_agent2_session_create():
    """新建会话。"""
    group = _agent2_group()
    if not _ensure_agent2(group):
        return jsonify({"status": "error", "message": "agent_service 不可用"})
    sid = _agent2_new_session(group)
    if sid is None:
        return jsonify({"status": "error", "message": "会话创建失败"})
    return jsonify({"status": "ok", "data": {"session_id": sid}})


@app.route("/api/agent2/sessions/<sid>", methods=["DELETE"])
def api_agent2_session_delete(sid):
    """删除会话。"""
    agent_id = _ensure_agent2(_agent2_group()) or ""
    headers = _agent2_headers()
    try:
        httpx.delete(f"{AGENT2_BASE}/sessions/{sid}",
                     params={"agent_id": agent_id}, headers=headers, timeout=30)
    except Exception:
        pass
    return jsonify({"status": "ok", "message": "已删除"})


@app.route("/api/agent2/sessions/<sid>/messages", methods=["GET"])
def api_agent2_session_messages(sid):
    """历史消息（翻译成现有 OpenAI 格式）。agent_id 可由调用方指定（查 worker 历史时传 worker agent）。"""
    headers = _agent2_headers()
    agent_id = request.args.get("agent_id") or _ensure_agent2(_agent2_group()) or ""
    try:
        r = httpx.get(f"{AGENT2_BASE}/sessions/{sid}/messages",
                      params={"agent_id": agent_id}, headers=headers, timeout=30)
        r.raise_for_status()
        raw = r.json().get("messages") or []
        return jsonify({"status": "ok", "data": _agent2_to_openai(raw)})
    except Exception:
        return jsonify({"status": "ok", "data": []})


def _agent2_to_openai(raw_msgs):
    """agent_service Msg JSON → OpenAI 格式 [{role, content, tool_calls}]。"""
    out = []
    for m in raw_msgs or []:
        role = m.get("role")
        blocks = m.get("content") or []
        text = ""
        tool_calls = []
        for b in blocks:
            bt = b.get("type")
            if bt == "text":
                text += b.get("text", "")
            elif bt == "tool_call":
                tool_calls.append({"id": b.get("id"), "type": "function",
                                   "function": {"name": b.get("name"), "arguments": b.get("input", "")}})
        if role == "user":
            out.append({"role": "user", "content": text})
        elif role == "assistant":
            out.append({"role": "assistant", "content": text,
                        "tool_calls": tool_calls if tool_calls else None})
    return out


@app.route("/api/agent2/confirm", methods=["POST"])
def api_agent2_confirm():
    """HITL 确认：decisions=[{id, confirmed}] → UserConfirmResultEvent 续跑。"""
    data = request.get_json(silent=True) or {}
    session_id = data.get("session_id", "default")
    decisions = data.get("decisions") or []
    pending = _AGENT2_PENDING.get(session_id)
    if not pending:
        def _err():
            yield "data: " + json.dumps({"event": "error", "data": "无待确认操作"}, ensure_ascii=False) + "\n\n"
        return Response(_err(), mimetype="text/event-stream")

    agent_id = _ensure_agent2(_agent2_group()) or ""
    headers = _agent2_headers()
    full_text = {"v": ""}

    def _translate(evt):
        t = evt.get("type")
        if t == "TEXT_BLOCK_DELTA":
            d = evt.get("delta", "") or ""
            full_text["v"] += d
            return {"event": "delta", "data": d}
        if t == "TOOL_CALL_START":
            return {"event": "tool", "data": evt.get("tool_call_name") or ""}
        if t == "REQUIRE_USER_CONFIRM":
            pending2 = {"reply_id": evt.get("reply_id"), "tool_calls": evt.get("tool_calls") or []}
            _AGENT2_PENDING[session_id] = pending2
            return {"event": "confirm_required", "data": [
                {"id": tc.get("id"), "name": tc.get("name"), "input": tc.get("input")}
                for tc in pending2["tool_calls"]
            ]}
        return None

    def gen():
        try:
            confirm_results = []
            by_id = {tc.get("id"): tc for tc in pending["tool_calls"]}
            for d in decisions:
                tc = by_id.get((d or {}).get("id"))
                if tc is not None:
                    confirm_results.append({"confirmed": bool(d.get("confirmed")), "tool_call": tc})
            input_event = {"type": "USER_CONFIRM_RESULT", "reply_id": pending["reply_id"],
                           "confirm_results": confirm_results}
            r = httpx.post(f"{AGENT2_BASE}/chat/", json={
                "agent_id": agent_id, "session_id": session_id, "input": input_event,
            }, headers=headers, timeout=60)
            if r.status_code >= 400:
                yield "data: " + json.dumps({"event": "error", "data": f"HTTP {r.status_code}"}, ensure_ascii=False) + "\n\n"
                return
            with httpx.stream("GET", f"{AGENT2_BASE}/sessions/{session_id}/stream",
                              params={"agent_id": agent_id}, headers=headers,
                              timeout=(None, 30, None, None)) as up:
                for line in up.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        evt = json.loads(line[5:].strip())
                    except Exception:
                        continue
                    translated = _translate(evt)
                    if translated:
                        yield "data: " + json.dumps(translated, ensure_ascii=False) + "\n\n"
                    if evt.get("type") == "REQUIRE_USER_CONFIRM":
                        return  # 再次停车，等下一次 confirm
        except httpx.ReadTimeout:
            pass  # 静默超时：leader 已收敛
        except Exception as e:
            yield "data: " + json.dumps({"event": "error", "data": str(e)}, ensure_ascii=False) + "\n\n"
        finally:
            yield "data: " + json.dumps({"event": "done", "data": full_text["v"]}, ensure_ascii=False) + "\n\n"

    return Response(gen(), mimetype="text/event-stream")


def _parse_schedule_mode(description: str):
    """从 schedule 的 description 解析 mode + target（flow/skill 模式的固定文案，本模块组装）。"""
    desc = description or ""
    m = re.search(r"工作流「(.+?)」", desc)
    if m:
        return "flow", m.group(1)
    m = re.search(r"技能「(.+?)」", desc)
    if m:
        return "skill", m.group(1)
    return "agent", ""


@app.route("/api/agent-schedules", methods=["GET"])
def api_agent_schedules():
    """自主运行定时任务列表（agent_service schedule，唤醒 leader 自主执行）。"""
    if not _ensure_agent2(""):
        return jsonify({"status": "error", "message": "agent_service 不可用"})
    headers = _agent2_headers()
    try:
        r = httpx.get(f"{AGENT2_BASE}/schedule/", headers=headers, timeout=30)
        r.raise_for_status()
        schedules = r.json().get("schedules") or []
        out = []
        for rec in schedules:
            data = rec.get("data") or {}
            description = data.get("description") or ""
            mode, target = _parse_schedule_mode(description)
            out.append({
                "schedule_id": rec.get("id"),
                "name": data.get("name") or "",
                "cron": data.get("cron_expression") or "",
                "description": description,
                "mode": mode,
                "target": target,
                "permission_mode": data.get("permission_mode") or "dont_ask",
                "enabled": bool(data.get("enabled", True)),
            })
        return jsonify({"status": "ok", "data": out})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)})


def _local_timezone() -> str:
    """本地 IANA 时区名（定时任务 cron 触发时区）。FDE_TIMEZONE 可显式指定。"""
    tz = os.environ.get("FDE_TIMEZONE", "").strip()
    if tz:
        return tz
    try:
        from tzlocal import get_localzone
        return get_localzone().key
    except Exception:
        return "Asia/Shanghai"


@app.route("/api/agent-schedules", methods=["POST"])
def api_agent_schedule_create():
    """创建自主运行定时任务（按 cron 唤醒对应组 leader，按 mode 执行）。

    mode：
    - agent：leader 按 description 自由执行（现状，开放式任务）
    - flow ：leader 只调 platform_run_flow 触发确定性 DAG
    - skill：leader 按已沉淀 skill 的固定步骤执行
    """
    agent_id = _ensure_agent2(_agent2_group())
    if not agent_id:
        return jsonify({"status": "error", "message": "agent_service 不可用"})
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    cron = (data.get("cron") or "").strip()
    if not name or not cron:
        return jsonify({"status": "error", "message": "任务名和 cron 不能为空"})
    mode = (data.get("mode") or "agent").strip()
    # 按 mode 组装 description：flow/skill 写死执行指令，避免 leader 自由发挥
    if mode == "flow":
        flow_name = (data.get("flow_name") or "").strip()
        if not flow_name:
            return jsonify({"status": "error", "message": "flow 模式需要指定工作流"})
        description = (
            f"执行工作流「{flow_name}」。你的唯一任务是调用平台工具 "
            f"platform_run_flow(name=\"{flow_name}\") 并回报结果，不要自由发挥或做其他操作。"
        )
    elif mode == "skill":
        skill_name = (data.get("skill_name") or "").strip()
        if not skill_name:
            return jsonify({"status": "error", "message": "skill 模式需要指定技能"})
        description = (
            f"执行已沉淀技能「{skill_name}」。按技能库中该技能的固定步骤调用工具完成，"
            f"不要自由发挥或偏离步骤。"
        )
    else:  # agent
        description = (data.get("description") or "").strip()
    headers = _agent2_headers()
    payload = {
        "name": name,
        "description": description,
        "cron_expression": cron,
        "timezone": _local_timezone(),
        "agent_id": agent_id,
        "chat_model_config": {
            "type": "deepseek_credential", "credential_id": _agent2_cred(),
            "model": _AGENT2_MODEL or "deepseek-v4-pro", "parameters": {},
        },
        "enabled": bool(data.get("enabled", True)),
        "permission_mode": data.get("permission_mode") or "dont_ask",
    }
    try:
        r = httpx.post(f"{AGENT2_BASE}/schedule/", json=payload, headers=headers, timeout=30)
        r.raise_for_status()
        return jsonify({"status": "ok", "data": r.json()})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)})


@app.route("/api/agent-schedules/<sid>/toggle", methods=["POST"])
def api_agent_schedule_toggle(sid):
    """启用/禁用定时任务。"""
    data = request.get_json(silent=True) or {}
    headers = _agent2_headers()
    try:
        r = httpx.patch(f"{AGENT2_BASE}/schedule/{sid}",
                        json={"enabled": bool(data.get("enabled", True))},
                        headers=headers, timeout=30)
        r.raise_for_status()
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)})


@app.route("/api/agent-schedules/<sid>", methods=["DELETE"])
def api_agent_schedule_delete(sid):
    """删除定时任务。"""
    headers = _agent2_headers()
    try:
        r = httpx.delete(f"{AGENT2_BASE}/schedule/{sid}", headers=headers, timeout=30)
        r.raise_for_status()
    except Exception:
        pass
    return jsonify({"status": "ok", "message": "已删除"})


@app.route("/api/skills")
def api_skills():
    """skill 列表。默认已发布（approved，供下拉）；?all=1 返回全部（含状态，供协同总览工具区）。"""
    from fde_platform import skills
    all_skills = request.args.get("all") == "1"
    # ?group= 按「本组 ∪ 平台级」过滤（不给 = 全量，平台管理视角）
    group = (request.args.get("group") or "").strip() or None
    src = (skills.list_skills(module=group) if all_skills
           else skills.published_skills(module=group))

    def _fmt(s):
        item = {
            "id": s.get("id"),
            "name": s["name"],
            "description": s.get("description", ""),
            "trigger": s.get("trigger", ""),
            "module": s.get("module") or "",
            "steps": [{"tool": st.get("tool", ""), "args": st.get("args", {}),
                       "output": st.get("output", "")}
                      for st in s.get("steps", [])],
        }
        if all_skills:
            item.update({
                "status": s.get("status"),
                "version": s.get("version"),
                "score": s.get("score"),
                "rating_count": s.get("rating_count"),
                "usage_count": s.get("usage_count"),
            })
        return item

    return jsonify({"status": "ok", "data": [_fmt(s) for s in src]})


@app.route("/api/skills/<int:skill_id>/approve", methods=["POST"])
def api_skill_approve(skill_id):
    """审批发布 skill（仅 admin）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    from fde_platform import skills
    return jsonify({"status": "ok", "data": skills.approve(skill_id)})


@app.route("/api/skills/<int:skill_id>/deprecate", methods=["POST"])
def api_skill_deprecate(skill_id):
    """弃用 skill（仅 admin）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    from fde_platform import skills
    return jsonify({"status": "ok", "data": skills.deprecate(skill_id)})


@app.route("/api/skills/<int:skill_id>/rate", methods=["POST"])
def api_skill_rate(skill_id):
    """给 skill 评分（仅 admin，0~5 累计平均）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    from fde_platform import skills
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"status": "ok", "data": skills.rate(skill_id, body.get("score"))})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)})


@app.route("/api/flows", methods=["GET"])
def api_flows():
    """列出全部工作流（含 group/key/name/description/nodes）；?group= 过滤。"""
    from fde_platform import flow
    group = (request.args.get("group") or "").strip()
    flows = flow.list_flows()
    if group:
        flows = [f for f in flows if f.get("group") == group]
    return jsonify({"status": "ok", "data": flows})


@app.route("/api/flows", methods=["POST"])
def api_flow_save():
    """保存工作流（写盘 app/<组>/_flow_<key>.yaml）。仅 admin。支持结构化或 YAML 文本。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可保存流程"}), 403
    data = request.get_json(silent=True) or {}
    from fde_platform import flow
    yaml_text = (data.get("yaml_text") or "").strip()
    if yaml_text:
        import yaml
        try:
            parsed = yaml.safe_load(yaml_text)
        except Exception as e:
            return jsonify({"status": "error", "message": f"YAML 解析失败：{e}"})
        if not isinstance(parsed, dict):
            return jsonify({"status": "error", "message": "YAML 内容应为对象"})
        result = flow.save_flow(
            (data.get("group") or "").strip(), (parsed.get("key") or "").strip(),
            (parsed.get("name") or "").strip(), (parsed.get("description") or "").strip(),
            parsed.get("nodes") or [],
        )
    else:
        result = flow.save_flow(
            (data.get("group") or "").strip(), (data.get("key") or "").strip(),
            (data.get("name") or "").strip(), (data.get("description") or "").strip(),
            data.get("nodes") or [],
        )
    if "error" in result:
        return jsonify({"status": "error", "message": result["error"]})
    return jsonify({"status": "ok", "data": result})


@app.route("/api/flows/<group>/<key>", methods=["DELETE"])
def api_flow_delete(group, key):
    """删除工作流（删 app/<组>/_flow_<key>.yaml）。仅 admin。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可删除流程"}), 403
    from fde_platform import flow
    result = flow.delete_flow(group, key)
    if "error" in result:
        return jsonify({"status": "error", "message": result["error"]})
    return jsonify({"status": "ok", "data": result})


@app.route("/api/flow-runs")
def api_flow_runs():
    """最近 N 条 flow 运行历史（协同总览时间线用）。?limit= 条数，?group= 按组过滤。"""
    from fde_platform import flow
    limit = request.args.get("limit", "20")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 20
    group = (request.args.get("group") or "").strip() or None
    return jsonify({"status": "ok", "data": flow.list_runs(limit, module=group)})


@app.route("/api/scheduler-jobs", methods=["GET"])
def api_scheduler_jobs():
    """定时任务（scheduler）清单 + 最近运行。?group= 按组过滤。"""
    from fde_platform import scheduler
    group = (request.args.get("group") or "").strip() or None
    out = []
    for j in scheduler.list_jobs(group=group):
        last = scheduler.get_last_run(j["id"])
        try:
            params = json.loads(j.get("params_json") or "{}")
        except (ValueError, TypeError):
            params = {}
        out.append({
            "id": j["id"],
            "app_name": j.get("app_name") or "",
            "service": j.get("service") or "",
            "cron": j.get("cron_expr") or "",
            "enabled": bool(j.get("enabled", True)),
            "description": j.get("description") or "",
            "run_as_user": j.get("run_as_user") or "",
            "params": params,
            "last_run": last,
        })
    return jsonify({"status": "ok", "data": out})


def _scheduler_job_guard(group, job_id):
    """校验任务存在且属于指定组（组为空时不校验组）。返回 (job, err)。"""
    from fde_platform import scheduler
    job = scheduler.get_job(job_id)
    if not job:
        return None, "任务不存在"
    if group and not (job.get("app_name") or "").startswith(group + "/"):
        return None, f"任务不属于 {group} 组"
    return job, None


@app.route("/api/scheduler-jobs", methods=["POST"])
def api_scheduler_job_create():
    """创建定时任务（仅 admin，app_name 必须属于指定组）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    from fde_platform import scheduler
    data = request.get_json(silent=True) or {}
    group = (data.get("group") or "").strip()
    app_name = (data.get("app_name") or "").strip()
    if group and not app_name.startswith(group + "/"):
        return jsonify({"status": "error", "message": f"只能配置 {group} 组的应用"})
    ok, msg, jid = scheduler.create_job(
        app_name, data.get("service", ""), data.get("cron", ""),
        data.get("params"), data.get("run_as_user", ""),
        data.get("description", ""), "web", bool(data.get("enabled", True)),
    )
    if not ok:
        return jsonify({"status": "error", "message": msg})
    return jsonify({"status": "ok", "data": {"id": jid}, "message": msg})


@app.route("/api/scheduler-jobs/<int:job_id>/toggle", methods=["POST"])
def api_scheduler_job_toggle(job_id):
    """启用/停用定时任务（仅 admin + 组校验）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    from fde_platform import scheduler
    data = request.get_json(silent=True) or {}
    group = (data.get("group") or "").strip()
    _, err = _scheduler_job_guard(group, job_id)
    if err:
        return jsonify({"status": "error", "message": err})
    ok, msg = scheduler.set_enabled(job_id, bool(data.get("enabled", True)))
    return jsonify({"status": "ok", "message": msg})


@app.route("/api/scheduler-jobs/<int:job_id>/run", methods=["POST"])
def api_scheduler_job_run(job_id):
    """立即运行定时任务（仅 admin + 组校验）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    from fde_platform import scheduler
    group = (request.get_json(silent=True) or {}).get("group", "").strip()
    _, err = _scheduler_job_guard(group, job_id)
    if err:
        return jsonify({"status": "error", "message": err})
    result = scheduler.run_job_now(job_id)
    return jsonify({"status": "ok", "data": result})


@app.route("/api/scheduler-jobs/<int:job_id>", methods=["DELETE"])
def api_scheduler_job_delete(job_id):
    """删除定时任务（仅 admin + 组校验）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    from fde_platform import scheduler
    group = (request.args.get("group") or "").strip()
    _, err = _scheduler_job_guard(group, job_id)
    if err:
        return jsonify({"status": "error", "message": err})
    ok, msg = scheduler.delete_job(job_id)
    return jsonify({"status": "ok", "message": msg})


@app.route("/api/knowledge")
def api_knowledge():
    """知识库概况：文件列表 + 索引状态（供 AI管家 知识库区）。"""
    from fde_platform import rules_admin
    files = rules_admin._list_files()
    status = rules_admin._index_status()
    return jsonify({"status": "ok", "data": {"files": files, "index": status}})


@app.route("/api/knowledge/upload", methods=["POST"])
def api_knowledge_upload():
    """上传知识文件（仅 admin，自动增量索引）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    import threading
    from fde_platform import knowledge_graph, rules_admin
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"status": "error", "message": "缺少文件"}), 400
    name = Path(f.filename).name
    if not name.lower().endswith((".md", ".txt")):
        return jsonify({"status": "error", "message": "仅支持 .md/.txt 文件"}), 400
    rules_admin.RULES_DIR.mkdir(parents=True, exist_ok=True)
    f.save(rules_admin.RULES_DIR / name)
    content = (rules_admin.RULES_DIR / name).read_text(encoding="utf-8")
    threading.Thread(
        target=knowledge_graph.add_doc_sync, args=("rules", rules_admin._doc_id(name), content), daemon=True
    ).start()
    return jsonify({"status": "ok", "name": name})


@app.route("/api/knowledge/<name>", methods=["DELETE"])
def api_knowledge_delete(name):
    """删除知识文件（仅 admin，增量删索引）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    import threading
    from fde_platform import knowledge_graph, rules_admin
    name = Path(name).name
    if not name or "/" in name or "\\" in name:
        return jsonify({"status": "error", "message": "非法文件名"}), 400
    p = rules_admin.RULES_DIR / name
    if p.is_file():
        p.unlink()
        threading.Thread(
            target=knowledge_graph.remove_doc_sync, args=("rules", rules_admin._doc_id(name)), daemon=True
        ).start()
    return jsonify({"status": "ok", "name": name})


@app.route("/api/knowledge/index", methods=["POST"])
def api_knowledge_index():
    """全量重建索引（仅 admin，后台执行）。"""
    u = users.session_user()
    if not (u and u.get("is_admin")):
        return jsonify({"status": "error", "message": "仅管理员可操作"}), 403
    import threading
    from fde_platform import knowledge_graph, rules_admin
    rules_admin._INDEX_STATE.update({"running": True, "done": False, "docs": 0, "nodes": 0, "edges": 0, "error": ""})

    def _run():
        try:
            r = knowledge_graph.build_index_sync("rules")
            rules_admin._INDEX_STATE.update({"done": True, "docs": r.get("docs", 0)})
        except Exception as e:
            rules_admin._INDEX_STATE.update({"error": f"{type(e).__name__}: {e}"})
        finally:
            rules_admin._INDEX_STATE["running"] = False

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"status": "ok"})


@app.route("/api/knowledge/status")
def api_knowledge_status():
    """索引状态（含异步索引进度）。"""
    from fde_platform import rules_admin
    return jsonify({"status": "ok", "data": rules_admin._index_status()})


@app.route("/api/knowledge/query", methods=["POST"])
def api_knowledge_query():
    """知识库语义查询（LightRAG 检索 + LLM 生成）。"""
    from fde_platform import knowledge_graph
    body = request.get_json(silent=True) or {}
    q = (body.get("q") or "").strip()
    if not q:
        return jsonify({"status": "error", "message": "问题不能为空"}), 400
    try:
        answer = knowledge_graph.query_sync("rules", q)
        return jsonify({"status": "ok", "answer": answer})
    except Exception as e:
        return jsonify({"status": "error", "message": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/agent-overview")
def api_agent_overview():
    """智能体总览：静态角色定义（agent_roles）+ 运行时状态（agent_service）。"""
    from fde_platform import agent_roles

    # 1. 静态角色定义（开发时定义，只读展示）。按当前应用组过滤：平台级角色 + 该组业务角色。
    group = (request.args.get("group") or "").strip()
    label = getattr(agent_roles, "_ROLE_LABEL", {})
    tmpl_by_type = {r.type: r for r in agent_roles.AGENT_ROLES}
    roles = []
    for rtype in sorted(agent_roles.ALL_ROLES):
        kind = "平台" if rtype in agent_roles.PLATFORM_ROLES else "业务"
        rgroup = agent_roles.role_group(rtype)  # 业务角色 → 组；平台角色 → None
        if group and rgroup is not None and rgroup != group:
            continue  # 其他组的业务角色：当前组页面不展示
        tmpl = tmpl_by_type.get(rtype)
        roles.append({
            "type": rtype,
            "label": label.get(rtype, rtype),
            "kind": kind,
            "group": rgroup,  # 归属组（平台角色为 None）
            "apps": agent_roles.ROLE_APPS.get(rtype, []),
            "tools": agent_roles.ROLE_PLATFORM_TOOLS.get(rtype, []),
            "description": tmpl.description if tmpl else "",
            "system_prompt": tmpl.system_prompt_template if tmpl else "",
        })

    # 2. 运行时状态（agent_service）
    runtime = {"teams": [], "session_count": 0, "agent_count": 0}
    try:
        ov_agent = _ensure_agent2("")
        if ov_agent:
            headers = _agent2_headers()
            r = httpx.get(f"{AGENT2_BASE}/sessions/", params={"agent_id": ov_agent},
                          headers=headers, timeout=30)
            if r.status_code == 200:
                sessions = r.json().get("sessions") or []
                runtime["session_count"] = len(sessions)
                for s in sessions:
                    sess = s.get("session") or {}
                    team = s.get("team")
                    if isinstance(team, dict):
                        members = []
                        for m in (team.get("members") or []):
                            agent = m.get("agent") or {}
                            members.append({
                                "name": (agent.get("data") or {}).get("name") or "worker",
                                "session_id": m.get("session_id"),
                            })
                        if members:
                            runtime["teams"].append({
                                "leader_session": sess.get("id"),
                                "members": members,
                            })
            r2 = httpx.get(f"{AGENT2_BASE}/agent/", headers=headers, timeout=30)
            if r2.status_code == 200:
                runtime["agent_count"] = len(r2.json().get("agents") or [])
    except Exception:
        pass

    # 3. 已沉淀 skill 库（经人工审批发布的可复用流程）
    from fde_platform import skills
    skill_list = [
        {"name": s["name"], "trigger": s["trigger"], "description": s["description"],
         "steps": [{"tool": st["tool"], "note": st["note"]} for st in s["steps"]]}
        for s in skills.published_skills()
    ]

    # 4. 定时任务（agent_service schedule，唤醒 leader 自主执行）
    schedules = []
    try:
        if _ensure_agent2(""):
            headers = _agent2_headers()
            r = httpx.get(f"{AGENT2_BASE}/schedule/", headers=headers, timeout=30)
            if r.status_code == 200:
                for rec in (r.json().get("schedules") or []):
                    data = rec.get("data") or {}
                    schedules.append({
                        "schedule_id": rec.get("id"),
                        "name": data.get("name") or "",
                        "cron": data.get("cron_expression") or "",
                        "enabled": bool(data.get("enabled", True)),
                        "permission_mode": data.get("permission_mode") or "dont_ask",
                    })
    except Exception:
        pass

    # 0. 编排器 leader（平台唯一顶层 agent，跨组，非 worker 角色）
    leader = {
        "name": "leader",
        "label": "多智能体编排器",
        "description": (
            "平台唯一的顶层编排 agent，是用户直接对话的入口。"
            "简单查询直接调用业务工具；复杂任务先建团队、按角色创建成员派活、再汇总回报；"
            "也负责配置定时任务（自主运行）与沉淀 skill。"
        ),
        "capabilities": [
            f"组建团队：{len(agent_roles.ALL_ROLES)} 个角色（业务 + 平台）",
            "定时任务：ScheduleCreate 唤醒自主运行",
            "业务工具按领域懒加载",
            "已沉淀 skill 库（触发条件匹配时遵循步骤）",
            "架构文档：跨应用编排的业务依据",
        ],
    }

    # 5. 最近一次编排执行（flow）进度
    try:
        from fde_platform import flow
        flow_run = flow.get_progress()
    except Exception:
        flow_run = None

    return jsonify({"status": "ok", "data": {
        "leader": leader, "roles": roles, "runtime": runtime,
        "skills": skill_list, "schedules": schedules, "flow_run": flow_run,
    }})


@app.route("/api/alerts")
def api_alerts():
    """通用告警列表：聚合多种来源，统一结构 {source, level, title, detail, time, module}。

    来源：库存预警（`psc/inventory_projection`）、定时任务失败（scheduler runs）、
    集成接口失败（integration call_logs）、Agent 主动上报（agent_alerts）。

    **`module` = 归属应用组**（空串 = 平台级）；`?group=` 给定时按「本组 ∪ 平台级」过滤
    （不给 = 全量，平台管理视角）。2026-09-26 加：此前四条来源都不带组，在 A 组的
    AI管家里会看到 B 组的告警 —— 其中「库存预警」最露骨：它**无条件**直调
    `psc/inventory_projection`，跟当前组毫无关系。
    """
    group = (request.args.get("group") or "").strip() or None

    def _vis(module: str) -> bool:
        """该条在本组视角下是否可见（本组 ∪ 平台级）。"""
        return (not group) or module in ("", group)

    alerts = []
    # 1. 库存预警（alert_type 非「无」）—— 这个源**本身属于 psc**（平台直调它的投影服务），
    #    所以归属写死 psc；并且只在 psc 视角（或无组视角）才去拉，别人的组不再被串进来。
    if not group or group == "psc":
        try:
            result = platform.call("psc/inventory_projection", "list", ctx=users.current_caller_ctx())
            items = (result or {}).get("items", []) if isinstance(result, dict) else []
            for it in items:
                at = it.get("alert_type")
                if at and at != "无":
                    alerts.append({
                        "source": "库存预警",
                        "level": "red" if at in ("缺货", "击穿最低", "击穿安全") else "amber",
                        "title": f"{it.get('material_no')} {at}",
                        "detail": f"{it.get('biz_date')} 余额 {it.get('balance')}",
                        "time": it.get("biz_date"),
                        "module": "psc",
                    })
        except Exception:
            pass
    # 2. 定时任务失败（scheduler runs）
    try:
        import sqlite3
        c = sqlite3.connect(str(config_path("scheduler.db")))
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT r.*, j.app_name AS app_name FROM runs r "
            "LEFT JOIN jobs j ON j.id = r.job_id "
            "WHERE r.status != 'ok' ORDER BY r.rowid DESC LIMIT 50"
        ).fetchall()
        c.close()
        for r in rows:
            # 组归属从**任务的 app_name**（`psc/xxx`）的前缀取；取不到 = 平台级
            mod = (r["app_name"] or "").split("/")[0]
            if not _vis(mod):
                continue
            alerts.append({
                "source": "定时任务",
                "level": "red",
                "title": f"任务 #{r['job_id']} 失败",
                "detail": r["error_message"] or r["status"] or "",
                "time": r["finished_at"] or r["started_at"],
                "module": mod,
            })
    except Exception:
        pass
    # 3. 集成接口失败（integration call_logs）
    try:
        import sqlite3
        c = sqlite3.connect(str(config_path("integration.db")))
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT * FROM call_logs WHERE status != 'success' ORDER BY rowid DESC LIMIT 50"
        ).fetchall()
        c.close()
        for r in rows:
            mod = (r["app_name"] or "").split("/")[0]
            if not _vis(mod):
                continue
            alerts.append({
                "source": "集成接口",
                "level": "amber",
                "title": f"{r['app_name']}.{r['method_name']}",
                "detail": r["error_msg"] or r["status"] or "",
                "time": r["created_at"],
                "module": mod,
            })
    except Exception:
        pass
    # 4. Agent 主动上报（platform_raise_alert 工具写入）
    try:
        from fde_platform import alerts as alerts_mod
        for a in alerts_mod.list_agent_alerts(module=group):
            alerts.append(a)
    except Exception:
        pass
    return jsonify({"status": "ok", "data": alerts})


# ── 错误页 ────────────────────────────────────────────────


@app.errorhandler(404)
def page_not_found(e):
    return render_template("error.html", message="页面不存在"), 404


# ── 集成接口管理 ──────────────────────────────────────────

@app.route("/integration")
def integration_page():
    ep_list = integration.list_endpoints()
    stats = integration.stats_by_target()
    return render_template("integration.html",
                           endpoints=ep_list, stats=stats,
                           apps=platform.app_names())


def _integration_guard(group, eid):
    """校验集成端点存在且属于指定组（组为空时不校验）。返回 (ep, err)。"""
    ep = [e for e in integration.list_endpoints() if e["id"] == eid]
    if not ep:
        return None, "端点不存在"
    if group and not (ep[0].get("app_name") or "").startswith(group + "/"):
        return None, f"端点不属于 {group} 组"
    return ep[0], None


@app.route("/api/integration/endpoints")
def api_integration_list():
    group = (request.args.get("group") or "").strip() or None
    return jsonify({"status": "ok", "data": integration.list_endpoints(group=group)})


@app.route("/api/integration/discover")
def api_integration_discover():
    group = (request.args.get("group") or "").strip() or None
    report = scanner.scan_report(platform)
    external = integration.discover(platform, group=group)
    cross = integration.cross_group_calls(report)
    if group:
        cross = [c for c in cross if (c.get("app_name") or "").startswith(group + "/")]
    return jsonify({"status": "ok", "data": {"external": external, "cross_group": cross}})


@app.route("/api/integration/endpoints/<int:eid>")
def api_integration_get(eid):
    all_eps = integration.list_endpoints()
    ep = [e for e in all_eps if e["id"] == eid]
    if not ep:
        return jsonify({"status": "error", "message": "端点不存在"}), 404
    return jsonify({"status": "ok", "data": ep[0]})


@app.route("/api/integration/endpoints", methods=["POST"])
def api_integration_save():
    d = request.get_json(silent=True) or {}
    group = (d.get("group") or "").strip()
    app_name = (d.get("app_name") or "").strip()
    if group and not app_name.startswith(group + "/"):
        return jsonify({"status": "error", "message": f"只能配置 {group} 组的应用"}), 403
    eid = integration.save_endpoint(
        app_name=app_name,
        method_name=d.get("method_name", ""),
        target=d.get("target", ""),
        kind=d.get("kind", "external"),
        url=d.get("url") or None,
        http_method=d.get("http_method", "POST"),
        content_type=d.get("content_type", "application/json"),
        auth_type=d.get("auth_type", "none"),
        auth_param_name=d.get("auth_param_name") or None,
        auth_credential=d.get("auth_credential") or None,
        extra_headers=d.get("extra_headers") or None,
        timeout_s=int(d.get("timeout_s", 30)),
        retries=int(d.get("retries", 1)),
        mock_enabled=bool(d.get("mock_enabled")),
        mock_data=d.get("mock_data") or None,
    )
    return jsonify({"status": "ok", "id": eid})


@app.route("/api/integration/endpoints/<int:eid>", methods=["DELETE"])
def api_integration_delete(eid):
    group = (request.args.get("group") or "").strip()
    _, err = _integration_guard(group, eid)
    if err:
        return jsonify({"status": "error", "message": err}), 403
    integration.delete_endpoint(eid)
    return jsonify({"status": "ok"})


@app.route("/api/integration/test/<int:eid>", methods=["POST"])
def api_integration_test(eid):
    """连通测试（复用 integration.test_endpoint，含自动 GET 方法探测）。"""
    result = integration.test_endpoint(eid)
    code = 200 if result.get("status") == "ok" else 400
    return jsonify(result), code


@app.route("/api/integration/logs")
def api_integration_logs():
    target = request.args.get("target")
    limit = int(request.args.get("limit", 50))
    return jsonify({"status": "ok", "data": integration.recent_logs(target, limit)})


@app.route("/api/integration/stats")
def api_integration_stats():
    return jsonify({"status": "ok", "data": integration.stats_by_target()})
