# 阅笺 · 比赛部署

更新现有公网 IP 测试站请先读 [IP83 更新指南及新对话提示词](IP83.md)。

## 本地启动

需要 Node 22.12+、Linux 容器模式的 Docker 和 Compose v2。在仓库根目录执行以下命令，使用独立项目名和全新卷。先在部署环境安全设置 `READER_DB_PASSWORD`，使用随机长字母数字串，持久保存，重启复用。不要把凭据写进仓库。构建上下文不包含 backend/.env。

```sh
cd frontend
npm ci
npm run build
cd ../deploy
docker compose -p reader743 up --build -d --wait
docker compose -p reader743 ps
```

打开 http://127.0.0.1:8080 。不使用 localhost 替代该地址。空书库点击原创示例，等待异步入库后打开。可阅读、标注、整理笔记与草稿。默认问答关闭。迁移容器按 Harness、App 顺序运行，成功后退出，API 启动只核验版本。停止使用 `docker compose -p reader743 stop`，保留数据卷。修改静态资源后重新构建前端。更新 API 容器后重启 web 以重新解析上游地址。

## 公开环境

本方案适用于独占 443 的 Linux 主机，需 Docker Compose 2.24.4 或以上、Python 3、OpenSSL 和已构建的前端。已有网关占用 443 时先核对代理链，不要直接启动。只同步部署所需源码和干净的前端产物，不复制本地 .env、数据库卷、书籍、测试输出和归档。

在主机上配置 DNS、可信证书和自动续期。用受控环境注入下列配置，禁止把口令写入仓库或命令历史。

| 参数 | 要求 |
|---|---|
| READER_DOMAIN | 小写域名，不含协议、端口和路径 |
| READER_CERT_DIR | 仅含 fullchain.pem 和 privkey.pem 的专用绝对目录，使用普通文件，私钥权限 0600 |
| READER_ADMIN_PASSWORD、READER_DB_PASSWORD | 两个独立的 32 至 128 位随机字母数字串，重启复用 |
| READER_UPLOAD_MIB | 默认 1024，所有访客累计上传原文件上限，含未完成入库的文件。另行监控索引、历史、日志和备份占用 |

首次必须使用全新独立项目和空卷。初始化 SQL 只在空卷执行，旧卷上的 reader 可能仍是超级用户。公开配置只发布 443，禁止额外发布 8080、数据库、API 或开发代理。公开配置强制关闭站点代付模型，不继承本地密钥。以下命令从 deploy 目录执行。

```sh
set -e
python3 preflight.py
live() { docker compose --env-file /dev/null -p readerlive -f compose.yaml -f public.yaml "$@"; }
live config -q
live up --build -d --wait db
live exec -T db psql -U reader -d reader -Atc 'SHOW is_superuser' | grep -qx off
live up --build -d --wait
live exec -T web nginx -t
curl --fail --silent --show-error --head "https://$READER_DOMAIN/"
```

在证书续期成功后用同样的 compose 参数执行 `exec -T web nginx -s reload`。配置未提供证书签发服务。入口假定浏览器直连 Nginx，有 CDN 时需要重新核对来源 IP 和限流。单进程部署，SSE 禁用代理缓冲。应用身份使用随机令牌和独立访客 ID，HTTPS 下使用 __Host-reader、Secure、HttpOnly、SameSite=Strict，服务端仅保存令牌摘要。写入检查 Origin。禁止开启开发身份。

上线后从外网检查证书链、首页、两组独立浏览器会话和合成书上传。监控磁盘、429、5xx、待处理任务和证书有效期。异常时先执行 `live stop web` 停止受理，必要时 `live stop api`，保留数据库卷。升级前用 `live exec -T db pg_dump -U reader_admin -d reader -Fc` 输出到受控备份目录，在独立库演练恢复，勿对线上库覆盖还原。不要在生产使用 down -v。

## 本地 HTTPS 验证

仓库根目录执行 `python deploy/rehearse.py`。需要本机 Docker、已有 ai-read-local:744、postgres:17、nginx:alpine 镜像、OpenSSL 和构建好的前端。仅绑定回环随机端口，使用临时自签证书、合成文件和独立数据库，挂载当前 app 源码验证，结束清理该临时项目。它不能证明公网证书、DNS、防火墙或正式镜像已经通过验证。

## 本地模型与管理员

默认 READER_MODEL=disabled。仅在明确获准发送相应数据且设置预算后，通过部署环境注入以下变量。首次真实验证应在全新、仅回环可访问的实例中只使用合成书，不能复用可能有待恢复任务的数据库。

| 变量 | 含义 |
|---|---|
| READER_MODEL | deepseek-v4-flash 或 deepseek-v4-pro，需先核对可用型号 |
| READER_API_KEY | 仅 API 容器使用的专用密钥，禁止进入前端、日志和版本控制 |
| READER_DAILY_FEN | UTC 每日允许预留的总分数，默认 0 |
| READER_CALL_FEN | 每次模型调用预留的分数，默认 0 |

每次请求发送前先原子预留，包含工具回合、失败和重试，不退回。按所选模型、输入上界、输出上界与保守价格计算单次预留。预留不足可能低估真实费用，配置变更不会重算旧记录。务必在供应商侧另外限制可用资金，未验证费用前保持关闭。紧急停用先停止 API，必要时撤销专用密钥。重新启用前检查未完成任务。宿主机管理员通过受控 Docker 权限执行以下只读查询，线上使用对应项目名与两个配置文件。

```sh
docker compose -p reader743 exec -T db psql -U reader -d reader -c "SELECT * FROM ai_read_app.model_budget ORDER BY day DESC LIMIT 7"
docker compose -p reader743 exec -T db psql -U reader -d reader -c "SELECT submission_status,delivery_status,count(*) FROM ai_read_app.tasks GROUP BY 1,2"
```

不要共享 Docker 权限或带凭据的 compose 展开结果。公开前确定保留期限、删除流程、上传总量和备份策略。当前会话 7 天过期，数据库中的业务内容不会随 Cookie 删除。应用没有账号找回、跨设备同步或管理后台。游客能重建身份，需监控磁盘、请求速率和预算。

## 阅读问答联网搜索

IP83 站点使用 `bocha.yaml` 将独立密钥文件 `../private/bocha_api_key` 只读挂载给 API，优先于环境变量。关闭时移除该覆盖文件并确保环境变量为空，重建 API 和 web。其他部署可在部署主机为 Compose 设置环境变量 `BOCHA_API_KEY`，本地直接运行后端时可写入 `backend/.env`。留空关闭。请勿提交密钥或把它放入前端环境变量。搜索使用站点的 博查 额度，与 DeepSeek 预算独立。公网启用前请在供应商侧检查额度和费用限制。

沿用当前站点的 Compose 文件组合，重新构建后端镜像、重建 api 服务并发布新版 frontend/dist。无需数据库迁移。API 容器需要能通过 HTTPS 访问 api.bochaai.com。登录后检查 /api/v1/books/workspace/policy 的 data.web_search 是否为 true，此字段仅表示已配置密钥。

关闭防剧透，输入“互联网上是如何解释关陇集团这一个概念的？”，勾选“联网搜索”，核对或改写关键词后发送。勾选后，阅读 Agent 可按需调用 `web__search`。未调用时界面显示“本轮未调用联网搜索”。工具仅向博查提交已确认的关键词和搜索参数，模型无法自行改写。一次执行中重复调用复用结果，最多返回五条摘要。关键词会默认填入当前问题，发送前请删除敏感信息。搜索摘要与来源会随任务保存，供模型参考。确认回答下方的 [网1] 等链接可打开，刷新后仍可查看。无匹配与服务失败各有提示。未勾选时不发起搜索。清空密钥并重建 api 可关闭功能。
