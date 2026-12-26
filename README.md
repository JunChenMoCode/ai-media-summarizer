# 🚀 Summary Studio

这是一个“音频直提 + ASR 加速 + LLM 分段 + 按需并行截图”的 AI 音视频与文档智能总结工具，提供 **FastAPI 后端** + **Vue3 前端** + **Bilibili MV3 浏览器扩展**，支持：

- 🎥 上传本地音视频（直传 MinIO）或粘贴 URL 导入（yt-dlp / 直链）
- 📄 AI 文档总结：支持上传或链接导入 **PDF / DOCX / PPTX / TXT / MD** 文档进行结构化分析与总结
- 📊 数据统计：标签词云图，直观展示分析内容的关键词分布
- 🕰️ 历史记录：自动记录最近查看的分析内容，支持快速回溯（已做精简缓存与配额保护）
- 🎨 现代卡片 UI：统一的新拟态（Neo-Brutalism）卡片设计，支持亮/暗主题切换
- 🧩 Bilibili Chrome 扩展（MV3）：后台 Service Worker 代理入队，一键提取 B 站视频
- 📋 异步任务管理：支持批量上传入队、进度日志追踪、实时取消与失败任务一键重试
- 🗂️ 分类管理：支持多级分类树、右键编辑/删除、安全移回根目录与环路防呆校验
- 🧠 一键生成文稿笔记、思维导图（G6 TreeGraph）、流式 AI 对话（WebSocket）
- 🌍 双语字幕翻译与双字幕联动展示、报告时间戳点击跳转视频
- 📚 课件按帧截图与并行 OCR（支持远程 VL 模型或本地 Tesseract）
- 🛡️ 全栈安全与工程加固：SSRF/`file://` 拦截、DOMPurify 防 XSS、日志与入库密钥脱敏、可选 `API_AUTH_TOKEN` 鉴权与平衡模式 CORS

## 🖼️ 产品截图

<p align="center">
  <img src="public/04a1be78-ea8c-4394-bc67-a62734c240a3.png" width="320" />
  <img src="public/0c2abf49-030a-438c-b3ef-f9b8c0677f2b.png" width="320" />
</p>
<p align="center">
  <img src="public/86dcbf59-369c-40f4-9540-8bc684574f88.png" width="320" />
  <img src="public/8a602e9f-3a43-40e2-9520-8d00300e0349.png" width="320" />
</p>
<p align="center">
  <img src="public/8d9046c5-edd0-4a4a-82a7-f55e87d2da99.png" width="320" />
  <img src="public/a199827e-c76b-4cfa-a59e-17e369b51ccf.png" width="320" />
</p>
<p align="center">
  <img src="public/a80cbe30-4fd4-482a-a9bd-728236d41b90.png" width="320" />
  <img src="public/aadc48e4-52f9-4059-97ff-9a11dbc30da3.png" width="320" />
</p>
<p align="center">
  <img src="public/af44f169-13d7-4f39-b505-bb5cde6c01b4.png" width="320" />
  <img src="public/ba541879-162c-4f19-a6c7-004ec42cf77e.png" width="320" />
</p>
<p align="center">
  <img src="public/bfe3949b-73dc-4722-afaa-293fbd1ecf31.png" width="320" />
  <img src="public/c4d645fa-6f45-478c-a694-0afffb7d94e9.png" width="320" />
</p>
<p align="center">
  <img src="public/d256fcfd-bdfb-4f7c-9212-9ae845dfaadf.png" width="320" />
  <img src="public/efe727ed-545a-4fe6-b0e7-327fdbd30272.png" width="320" />
</p>

## 🏗️ 架构概览

- 后端入口：`main.py`（精简 uvicorn 启动入口）
- 音视频核心分析引擎：`fast_video_summary.py`（音频流直提、线程安全 Faster-Whisper 缓存、LLM 分段、并行最佳帧截图）
- 后端模块：`leader_api/`（按单一职责拆分）
  - `leader_api/app.py`：FastAPI 应用工厂、`lifespan` 生命周期管理、平衡模式 CORS、可选 `API_AUTH_TOKEN` 鉴权中间件与 `/health` 探针
  - `leader_api/security.py`：外链 URL 安全校验（阻断 `file://` 与内网 SSRF）、重定向二次校验、流式有界下载与扩展名白名单
  - `leader_api/config_service.py`：全局配置合并（环境变量 / MySQL / 请求覆盖）、空值容错与密钥脱敏
  - `leader_api/media_utils.py`：MD5 计算、文档正文抽取、标题/标签提取、字幕语言检测与 Whisper 模型白名单
  - `leader_api/minio_store.py`：线程安全 MinIO 客户端、桶存在状态缓存、基于 `MINIO_PUBLIC_BASE_URL` 的本地预签名
  - `leader_api/mysql_store.py`：MySQL 连接池、自动 Schema/索引迁移、行锁事件版本控制与分类环路校验
  - `leader_api/task_store.py` & `leader_api/task_worker.py`：异步任务状态存储、队列恢复、真取消与后台视频/文档消费管线
  - `leader_api/minio_routes.py`：直传 MinIO 预签名接口
  - `leader_api/video.py`：外链音视频安全导入（直链 / yt-dlp）
  - `leader_api/analyze.py`：视频流式分析、详情/列表查询、标签词云与级联删除
  - `leader_api/file_routes.py`：文档上传/外链导入与流式总结接口
  - `leader_api/folder_routes.py`：分类树增删改查与资产归属移动
  - `leader_api/tasks_routes.py`：任务分页查询、入队、删除、重试与配置持久化
  - `leader_api/capture.py`：按时间点截帧（支持 MinIO 本地回退）
  - `leader_api/ocr.py`：课件截图并行 OCR（VL 模型 / 本地 Tesseract）
  - `leader_api/translate.py` & `leader_api/translate_routes.py`：懒加载 Transformers 双向字幕翻译
  - `leader_api/llm_routes.py`：WebSocket 流式对话、思维导图与课程笔记生成
- 前端：`frontend-vue/`（Vite 7 + Vue 3 + Pinia + Arco Design，全路由懒加载与按需拆包，DOMPurify 安全渲染）
- 浏览器扩展：`bilibili-extension/`（Chrome Manifest V3：`background.js` + `content.js`）

## 💾 存储策略（重要）

本项目默认优先使用 **MinIO**：

- 📹 上传音视频：`uploads/<job_id>/...`
- 📊 分析产物：`outputs/<job_id>/...`（Markdown 报告、关键帧与课件截图等）
- 📄 上传文档：`files/<md5>/...`（未启用 MinIO 时安全回退至本地 `storage/files/`，受文档后缀白名单约束）
- 🧹 服务端分析仅在系统临时目录处理中间文件，结束后自动清理并统一上传至 MinIO；删除资产时同步清理对应 MinIO 对象

## 🛠️ 运行依赖

- 🐍 Python **3.10+**
- 📦 Node.js **20.19+ 或 22+**（前端 Vite 7 构建要求）
- 🎬 FFmpeg（用于音频抽取与视频帧抓取）
- 🗄️ MinIO（音视频分析与对象存储必填）
- 🐬 MySQL **8.0+**（可选，默认启用；如需无数据库模式运行可设 `MYSQL_ENABLED=false`）
- 🐳 Docker & Docker Compose（推荐用于一键容器化部署）
- 👁️ 可选：Tesseract OCR（仅当选择 `Tesseract (Local)` 作为 OCR 引擎）

## 🐳 快速开始（方式一：Docker Compose 一键部署，推荐）

1. 复制环境变量模板并按需填写（可选，不填也可先启动并在前端设置页配置）：

```bash
cp .env.example .env
```

2. 构建并启动全部服务（内置 MySQL / MinIO / Backend 健康检查与有序依赖启动）：

```bash
docker compose up -d --build
```

3. 访问地址：
   - 前端 Web 页面：`http://localhost`（Nginx 自动通过 `/api/` 代理后端接口与 WebSocket，已放宽 `client_max_body_size` 至 `512M`）
   - 后端健康检查：`http://localhost:18000/health`
   - MinIO 控制台：`http://localhost:9001`（默认账号密码见 `.env.example`）

> 说明：生产构建模式下前端 `BACKEND URL` 默认自动指向同源 `/api`，并自动适配 `ws://` / `wss://` WebSocket 协议；容器内通过 `MINIO_ENDPOINT=minio:9000` 访问对象存储，同时基于 `MINIO_PUBLIC_BASE_URL=http://localhost:9000` 为浏览器生成可直接访问的预签名 URL。

## ⚡ 快速开始（方式二：本地开发）

### 1) 📥 安装 Python 依赖

```bash
pip install -r requirements.txt
```

### 2) ⚙️ 配置 `.env`

复制 `.env.example` 为 `.env`，然后按需修改（切勿将真实密钥提交到仓库）：

```bash
cp .env.example .env
```

常用环境变量说明：

```bash
# LLM / 供应商（也可直接在前端设置页配置）
OPENAI_API_KEY=你的Key
OPENAI_BASE_URL=https://api.siliconflow.cn/v1
LLM_MODEL=deepseek-ai/DeepSeek-V3

# MinIO（必填）
MINIO_ENDPOINT=127.0.0.1:9000
MINIO_ACCESS_KEY=minioadmin
MINIO_SECRET_KEY=minioadmin
MINIO_BUCKET=leader
MINIO_SECURE=false
# 可选：跨机器/容器部署时配置浏览器可达的公开地址
MINIO_PUBLIC_BASE_URL=http://127.0.0.1:9000

# MySQL（可选；不需要持久化时可设 MYSQL_ENABLED=false）
MYSQL_ENABLED=true
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=root
MYSQL_DATABASE=zongjie

# 安全与访问控制（可选；默认平衡模式兼容本地单人零配置使用）
# API_AUTH_TOKEN=               # 设置后启用全局 Bearer / X-API-Token 鉴权
# CORS_ALLOW_ORIGINS=           # 逗号分隔自定义允许跨域来源
# ALLOW_PRIVATE_NETWORK_URLS=false  # 仅在内网自建媒体源需要被抓取时设为 true
# MAX_UPLOAD_BYTES=52428800     # 单文档上传/下载大小上限（默认 50MB）

# 可选：yt-dlp 代理（YouTube 常用）
# YTDLP_PROXY=http://127.0.0.1:7897
```

### 3) 🗄️ 启动 MinIO

**方式 A：本地二进制**

```bash
.\minio.exe server E:\miniio --console-address ":9001"
```

**方式 B：Docker**

```bash
docker run -d --name leader-minio --restart unless-stopped ^
  -p 9000:9000 -p 9001:9001 ^
  -v E:\miniio:/data ^
  -e MINIO_ROOT_USER=minioadmin ^
  -e MINIO_ROOT_PASSWORD=minioadmin ^
  minio/minio server /data --console-address ":9001"
```

### 4) 🚀 启动后端（FastAPI）

```bash
python -m uvicorn main:app --host 0.0.0.0 --port 18000
```

### 5) 💻 启动前端（Vue3）

```bash
cd frontend-vue
npm install
npm run dev
```

打开前端后，在 **系统设置** 中确认 `BACKEND URL`（本地开发默认 `http://localhost:18000`，同时 Vite dev server 也支持 `/api` 代理）。

## 📋 任务列表（批量总结）

前端「任务列表」支持一次选择多个文件并批量入队：

- 音视频批量总结：选择视频/音频文件直传 MinIO，并提交对象 Key 创建后台分析任务
- 文档批量总结：支持 `.pdf` / `.docx` / `.pptx` / `.txt` / `.md`（旧版二进制 `.doc`/`.ppt` 请先另存为 `.docx`/`.pptx`）
- 标题命名方式：支持选择 **使用 AI 生成标题（推荐）** 或 **使用原文件名**
- 文档分析会自动提取报告末尾 `## Tags / ## 标签 / ## 关键词` 中的 3-5 个标签用于卡片展示与词云统计

## 🧩 Bilibili 浏览器扩展（Manifest V3）

1. 在 Chrome / Edge 打开 `chrome://extensions/` 并开启「开发者模式」；
2. 点击「加载已解压的扩展程序」，选择项目中的 `bilibili-extension/` 目录；
3. 打开 B 站首页、搜索页或排行榜，点击视频封面上的 **AI Analysis** 按钮即可通过后台 Service Worker 提交到 Summary Studio 任务队列；
4. 如后端不在默认 `http://localhost:18000` 或启用了 `API_AUTH_TOKEN`，可在扩展控制台通过 `chrome.storage.sync.set({ backendBaseUrl: '...', apiAuthToken: '...' })` 自定义。

## 👁️ OCR 引擎选择

前端 Settings 支持选择 OCR 引擎：

- `VL Model (Remote)`：走远程视觉语言模型（支持并行批处理）
- `Tesseract (Local)`：走本机 `tesseract` CLI（无需远程 API）

### 使用本地 Tesseract

1. 安装 Tesseract 并加入 `PATH`（Windows 常见路径：`C:\Program Files\Tesseract-OCR`）
2. tessdata 目录：优先读取环境变量 `TESSDATA_PREFIX`，未设置时默认使用 `<项目根目录>/model/tessdata`
3. 默认识别语言：`chi_sim+eng`，可用 `TESSERACT_LANG` 覆盖

## ✨ 近期重点优化记录

- **安全性**：全面封堵 6 处 SSRF 与 `file://` 读取漏洞；移除全部前后端日志与入库 `meta_json` 明文 API Key 泄露；前端全部 Markdown `v-html` 接入 `DOMPurify` 消毒与 PDF `<iframe>` 沙箱隔离；限制文档扩展名白名单与 Whisper 模型白名单；收紧默认 CORS 白名单并支持可选 `API_AUTH_TOKEN`。
- **稳定性与并发**：修复失败任务重试枚举校验失效、资产删除漏删 MinIO 对象、`capture_frame` 空回退与除零异常、分类更新误清父级与 404 吞错、SSE 流吞掉服务端业务错误、`localStorage` 写入 `"null"` 污染及音频频谱重复绑定报错；消除 MinIO N+1 `bucket_exists` 往返与事件循环同步阻塞，补齐 MySQL 关键索引与并发锁。
- **性能与部署**：前端 18.2MB `bg2.png` 压缩为 `495KB` `bg2.webp` 并清理冗余大图/依赖；全路由懒加载 + Vite 按需拆包；优化背景画布/音频可视化/聊天打字机/任务轮询与 B 站扩展 DOM 性能；补齐 `requirements.txt`、`.dockerignore`、Node 20 前端镜像、Nginx 请求体上限与 Docker Compose 健康检查。

## ❓ 常见问题排查

### 1) 分析完视频后播放器灰屏、0:00 播不了

通常是视频 `src` 指向了浏览器不可达的 MinIO 地址或跨机器地址。请检查：

- 在 `.env` / `docker-compose.yml` 中将 `MINIO_PUBLIC_BASE_URL` 配置为浏览器可直连的地址（如 `http://<宿主机IP>:9000`）
- MinIO `9000` 端口未被防火墙拦截

### 2) YouTube 导入失败

YouTube 在部分网络环境需要代理，可在 `.env` 中配置：

```bash
YTDLP_PROXY=http://127.0.0.1:7897
```

### 3) Tesseract 报 “缺少 chi_sim”

确保 `model/tessdata`（或 `TESSDATA_PREFIX` 指向目录）里存在对应的 `chi_sim.traineddata` / `eng.traineddata`。
