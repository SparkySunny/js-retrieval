# JS Retrieval

面向渗透测试的 JS 源码情报库：Acorn/Babel AST 切片、SQLite（精确元数据 + FTS5 + 本地向量）、SHA-256 增量索引、加权 RRF 混合检索；经 MCP 同时提供查询工具与增量索引工具。

## 结构与契约

```
js-retrieval/
├── js_retrieval/              Python 包：config / database / embeddings / indexer /
│                              search / api_input / api_search / cli / server
├── extractor/ast_extract.cjs  Node AST 提取器（Acorn/Babel，stdin/stdout JSON 协议）
├── roots/<域名>/<应用>/        索引着陆区：要进索引的 JS 一律放这里
├── sources/<域名>/             原始资产池：全站爬取超集，不直接索引
├── data/index.sqlite3          共享索引库（MCP 与 CLI 同库）
├── tests/                      AST 提取器测试（node）+ 单元/MCP 端到端测试（unittest）
└── tools/                      GPU 探针、MCP stdio 调试驱动等开发工具
```

目录契约与渗透工作流的完整说明在 [`../CLAUDE.md`](../CLAUDE.md)：新目标建 `roots/<域名>/<应用>/`，文件落盘后调 `index_root`，查询用 `root_path` 限定项目。

检索管线：

```
JS / MJS / CJS / TS / TSX
   → Acorn(JS)/Babel(TS)：AST 语义切片 + 源偏移 + webpack 引用
   → SQLite：精确元数据 B-tree + FTS5 + float32 向量（按模型名共存）
   → exact(3.0) + FTS5(1.0) + vector(1.2) 加权 RRF
   → MCP 查询工具
```

- 语义层用中英混合模型 `jinaai/jina-embeddings-v2-base-zh`；小库 NumPy 暴力余弦，不引入向量库或网络服务，RRF 确定性融合，无重排模型。
- 原始文件与 AST UTF-16 偏移是唯一源码真值；查询结果不回写任何文件。
- 索引默认跳过 `.git`、`node_modules`、虚拟环境目录。

## 安装

```powershell
npm install                                                 # AST 提取器依赖
python -m venv .venv
.venv\Scripts\python -m pip install -e .                   # 安装包并注册 js-retrieval 命令
.venv\Scripts\python -m pip install -r requirements-gpu.txt # 可选：GPU 嵌入
```

首次启用向量会下载本地模型（约 0.64 GB），只在本地推理。只想先验证结构/精确检索时给 index 加 `--no-embeddings`。

## 索引（增量）

```powershell
js-retrieval index www.example.com/app-web                     # roots/ 下的相对项目目录
js-retrieval index --root <绝对路径> --no-embeddings               # 任意目录；--force 全量重解析
js-retrieval status                                               # 索引健康度
js-retrieval relocate-root --from <旧绝对路径> --to <新绝对路径>   # 移动文件后改写库内路径
```

重复运行按 SHA-256 去重，只解析新增/变更文件，并清理已从该 root 移除的记录；多个 root 互不影响。MCP 侧等价物：`index_root(project_dir="<域名>/<应用>")` 与 `index_status()`。

## 查询

CLI 一次性查询（等价于 MCP 的 `search_modules`）：

```powershell
js-retrieval search "设备指纹 token 生成"
js-retrieval search constToken --symbol constToken
js-retrieval search 835 --module-id 835
js-retrieval search 优惠券 --root-path "D:\Desktop\Pentest_Program\mcp\js-retrieval\roots\www.example.com\app-web"
```

MCP 查询工具：`search_modules`（混合检索）/ `get_module`（取 AST 切片）/ `refs`（webpack 数字依赖与反向引用）/ `grep_source`（范围受限字面精查）。

接口检索：`normalize_api_request` / `resolve_api` / `get_api`。输入规范器与检索器都接受 JSON 对象字符串或自然语言简写，如 `POST /orders`、`查询订单 GET /orders`，可附加 `params: page,status; body fields: skuId,quantity; module 835`。建议先规范化检查 method/path 再检索。显式 method、path、host、module、symbol 与字段都是硬约束，不匹配即返回空候选；具体路径可匹配 `${id}` / `:id` 动态段，多方法并列时不猜测。

```
normalize_api_request("POST /orders params: page,status; body fields: skuId,quantity")
resolve_api("POST /orders params: page,status; body fields: skuId,quantity")
get_api(api_id)
```

`resolve_api` 返回候选、字段、调用点证据与原始位置；再按 `api_id` 调 `get_api` 复核证据，或按返回的 `chunk_id` / `module_id` 用 `get_module` / `refs` 追踪跨模块引用。无候选或低置信度结果会提示补充方法、路径、字段或符号。

MCP 客户端配置（合并进已有配置，路径按实际位置替换）：

```json
"js-retrieval": {
  "type": "stdio",
  "command": "D:/Desktop/Pentest_Program/mcp/js-retrieval/.venv/Scripts/python.exe",
  "args": ["-m", "js_retrieval.server"],
  "env": {
    "PYTHONPATH": "D:/Desktop/Pentest_Program/mcp/js-retrieval",
    "JS_RETRIEVAL_DB": "D:/Desktop/Pentest_Program/mcp/js-retrieval/data/index.sqlite3"
  }
}
```

## 环境变量

| 变量 | 作用 |
|---|---|
| `JS_RETRIEVAL_DB` | 索引库路径（默认 `data/index.sqlite3`） |
| `JS_RETRIEVAL_ROOTS_DIR` | roots/ 基目录（默认 `roots/`，主要供测试注入） |
| `JS_RETRIEVAL_EXTRACTOR` | AST 提取器路径覆盖 |
| `JS_RETRIEVAL_VECTOR=0` | MCP/查询完全不加载向量模型 |
| `JS_RETRIEVAL_MODEL` | 嵌入模型名覆盖（改模型需重建向量） |
| `JS_RETRIEVAL_PROVIDERS` | ORT provider 顺序，逗号分隔（默认 `CUDAExecutionProvider,CPUExecutionProvider`） |
| `JS_RETRIEVAL_DLL_DIRS` | 额外 DLL 目录，`os.pathsep` 分隔（Windows 为 `;`） |
| `JS_RETRIEVAL_TRANSPORT` | `stdio`（默认）或 `http`：HTTP 模式 = 长驻 streamable-HTTP MCP 服务 |
| `JS_RETRIEVAL_HOST` | HTTP 模式监听地址（默认 `127.0.0.1`；实验室跨机用 `serve_http.ps1` 绑 host-only 网卡） |
| `JS_RETRIEVAL_PORT` | HTTP 模式端口（默认 `8765`，路径 `/mcp`） |

### HTTP 服务模式（跨机共享）

stdio 模式下每个客户端连接各自拉起一个子进程（各加载一份嵌入模型）；HTTP 模式是
**一个长驻进程、一份常驻显存的模型、同一个索引状态**，Kali 侧 `.mcp.json` 直接：

```json
"js-retrieval": { "type": "http", "url": "http://192.168.254.1:8765/mcp" }
```

不再依赖 SSH 转发与 Windows sshd。要点：改动代码后须重启进程（stdio 是每次连接
自动换新）；监听地址只绑 host-only 网卡并用防火墙规则限定来源网段——这个索引库
本身就是渗透情报（接口、token），不要暴露到物理网卡。防火墙一次性规则（管理员）：

    netsh advfirewall firewall add rule name="js-retrieval MCP (VMnet8)" dir=in action=allow protocol=TCP localport=8765 remoteip=192.168.254.0/24

## GPU 嵌入（可选）

CPU 环境直接 `pip install -e .` 即可。要在 NVIDIA GPU 上跑嵌入（索引与 MCP 查询两侧都受益），在 venv 里加装：

```powershell
.venv\Scripts\python -m pip install -r requirements-gpu.txt
```

- `onnxruntime-gpu[cuda,cudnn]` 会把 CUDA 13 / cuDNN 9 运行库作为 nvidia-* pip wheel 一起装好，**不需要安装 CUDA Toolkit**；要求驱动支持 CUDA 13.0+。
- PyPI 的 onnxruntime-gpu ≥1.27 按 CUDA 13 构建；最后的 CUDA 12 版本是 1.26.0（需 12.8+ 运行库，torch cu121 自带的 DLL 不够新，别混用）。
- `js_retrieval.embeddings` 构造模型前调用 `onnxruntime.preload_dlls()`，默认 provider 顺序 `CUDAExecutionProvider → CPUExecutionProvider`，GPU 初始化失败自动回落 CPU，MCP 长跑不会中断。
- 验证：`tools/gpu_probe.py` 打印 session 实际 active providers；`tools/gpu_smoke_test.py` 跑真实模型冒烟。

## 范围与限制

- webpack object / plain-array / `Array(N).concat([...])` sparse module tables 按 AST 节点边界提取，chunk ID 支持多值；普通源文件按顶层函数、类、变量/对象声明切片；不识别的文件保留整文件块。
- TypeScript 由 Babel parser 解析；语法错误逐文件记录，不保留旧 hash 下的过期块。
- webpack 模块行号来自原始文件；压缩成单行的文件显示第 1 行，同时给出 JS UTF-16 offset、module ID 与短代码定位。
- 当前索引：107 文件 / 1857 切片已全部嵌入（jina-embeddings-v2-base-zh，实测 CUDA provider 激活）。
- 向量检索是全表余弦，适合数万级切片；更大规模再换 SQLite 向量扩展。向量模型升级后需重建 embedding。
- Agent 格式化 sidecar（按源文件 hash 绑定、不覆盖原文件）尚未实现；未经验证的格式化文本不得当作可执行代码。

## 验证

```powershell
node tests/test_ast_extractor.cjs
.venv\Scripts\python -m unittest discover -s tests -v     # 12 tests
```

设计文档：[js-retrieval-design.md](js-retrieval-design.md)。MCP stdio 级调试驱动：`tools/debug_e2e.py`。
