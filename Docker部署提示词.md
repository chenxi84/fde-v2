# FDE v2 Linux Docker 部署提示词（deepseek-harness）

> 使用说明：将下方代码块内容复制给目标 Linux 服务器上的 deepseek-harness，并把 `<填写实际路径，例如 /opt/fde-v2>` 替换为服务器上的真实项目目录。

```text
请帮我在当前 Linux 服务器上完成 FDE v2 平台的 Docker 部署，并完成部署后的验收。项目目录已上传到服务器（路径为：<填写实际路径，例如 /opt/fde-v2>，如果路径不对请先定位）。

一、部署目标
- 使用项目自带的 docker-compose.yml 部署完整平台：nginx（HTTPS 443）、fde-v2、agent-service、embed、postgres。
- 保留项目内现有配置和业务数据，尤其是：
  - config/ 下的平台配置（含 llm.db、llm_master.key、auth.db、agent_service.db、.secret_key 等）
  - app/ 下的应用代码与数据，当前包含 e2e、flh_admin、itpms 三个应用组，其中 flh_admin 有 19 个应用，itpms 有多个业务应用
- 不要清空、覆盖或重建 config/、app/ 下的现有数据，不要执行 demo_seed.py / simulate_data.py 等造数或清库脚本。
- 不要修改应用业务代码，不要删除现有应用组。

二、关键注意事项（务必检查）
1. 数据模式：
   - 当前业务数据保存在 app/<组>/<应用>/*.db（SQLite）中。
   - docker-compose.yml 默认设置了 DATABASE_URL=postgresql://fde:fde@postgres:5432/fdev2，这会让平台切换到空的 PostgreSQL，导致现有数据看不到。
   - 本次部署要求保留现有数据：请将 fde-v2 服务中的 DATABASE_URL 环境变量注释掉或移除，使平台使用挂载的现有 SQLite 数据库。请在修改前备份 docker-compose.yml。
   - 不要删除 postgres 服务和 ./pgdata（保留但可不使用），也不要删除任何 .db 文件。
2. 容器通过 volumes 挂载 ./config:/app/config 和 ./app:/app/app，请确认挂载路径正确、容器启动后能够读写。
3. 证书：
   - nginx 配置需要 certs/cert.pem 和 certs/key.pem。
   - 如果 certs 目录或证书不存在，请先生成自签证书：bash scripts/gen-cert.sh；确认 certs/key.pem 已存在。
   - logs 目录不存在时请先创建：mkdir -p logs。
4. 端口：
   - nginx 对外暴露 443 端口；确认服务器 443 未被占用，并确认云安全组/防火墙允许访问 443。
   - 不要修改默认的 admin/admin 登录逻辑，也不要打印 config 中的 API Key、密钥、密码等敏感信息。
5. 构建与网络：
   - Dockerfile 已配置清华 PyPI 源，embed 使用 hf-mirror；如 Docker Hub 拉取慢或失败，请配置可用的镜像加速或重试。
   - 先检查 docker、docker compose（或 docker-compose）是否可用；如缺失请安装并启动 Docker。
   - 不要跳过 embed 或 agent-service 服务；如果某个镜像构建失败，请先报告原因，不要擅自改业务代码。

三、执行步骤
1. 检查服务器环境：Docker、Docker Compose、openssl、磁盘空间、443 端口占用情况。
2. 进入项目目录，备份 docker-compose.yml，按上面说明处理 DATABASE_URL。
3. 创建 logs 目录，生成或确认 certs/cert.pem、certs/key.pem。
4. 执行构建并启动：
   docker compose build
   docker compose up -d
   如果系统只有旧版 compose，则使用 docker-compose 等价命令。
5. 等待所有容器启动完成，查看容器状态和日志，必要时处理启动失败问题。

四、验收要求
1. docker compose ps 显示 nginx、fde-v2、agent-service、embed、postgres 均为运行/健康状态（不健康的服务请查看日志并修复）。
2. 本机验证：
   curl -k -o /dev/null -w "%{http_code}\n" https://127.0.0.1/login
   应返回 200。
3. 登录验证（admin / admin）后确认：
   - /api/apps 返回的应有应用包含 itpms 与 flh_admin 的应用
   - https://127.0.0.1/view/itpms/ 可正常打开
   - https://127.0.0.1/view/flh_admin/ 可正常打开，flh_admin 有 23 个页面、19 个应用
   - 现有数据可见（不要只验证空页面）
4. 检查容器日志，确认没有启动异常、数据库异常、端口异常；不要向外部 LLM 发起大量消耗性请求。
5. 最终向我汇报：
   - 项目部署目录
   - docker compose ps 输出
   - 访问地址（https://<服务器IP> 或实际可访问地址）
   - 各项验收结果
   - 你修改过的配置文件及原因
   - 是否存在需要我人工处理的风险或后续建议
```
