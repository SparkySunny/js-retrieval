# JS 脚本库混合检索设计

日期：2026-12-03

## 目标

针对分散、非单体 JS/TS 脚本库提供低维护成本检索：精确符号/路径查找保证确定性，AST 单元切片与本地语义向量弥补同义表达和命名差异，最终返回带出处的局部代码，而不是要求 Agent 扫描全部脚本。

## 架构决策

| 责任 | 决策 | 原因 |
|---|---|---|
| JS AST | Acorn；TS/TSX 用 Babel parser | 成熟解析器负责语法树和源码 span，不再维护字符游走解析器 |
| 切片 | webpack factory/module 为一块；普通文件按顶层函数、类、变量/配置声明切块；无法细分时回退文件块 | webpack 模块 ID 易定位；普通源码保留独立语义单元；避免跨函数拼接 |
| 元数据与精确检索 | SQLite B-tree + FTS5 | 小型/中型脚本库单文件部署、事务和 hash 增量同步简单 |
| 语义向量 | FastEmbed 本地 `jinaai/jina-embeddings-v2-base-zh`；float32 blob 放 SQLite | 面向中文/英文混合查询，无外部向量服务；数万向量内 NumPy 全量 cosine 足够 |
| 合并 | 确定性加权 RRF：精确 3.0、FTS 1.0、向量 1.2 | 不需要额外重排模型；精确标识优先，但向量仍能补齐语义命中 |
| 在线接口 | MCP `normalize_api_request`、`resolve_api`、`get_api`、`search_modules`、`get_module`、`refs`、`grep_source` | 先规范输入，再定位接口调用点并回取证据；模块检索可追依赖和做字面复核；不提供任意代码执行入口 |
| 格式化 | 廉价模型生成 hash 绑定的旁路文本；原始源码和 AST span 永远不覆盖 | 模型输出可帮助阅读，但不是可靠 AST 真值；保持行号、引用和证据可追溯 |

## 索引协议

1. 扫描明确配置的 source root，跳过 VCS、虚拟环境、默认跳过 `node_modules`；不扫描整个 workspace。
2. SHA-256 不变且所需 embedding 仍有效时跳过；修改文件先解析成完整新结果，再用 SQLite 事务替换旧文件块；删除文件同步删除块。
3. 解析失败记录路径/hash/error 并移除旧块，避免返回过期源码；错误可从 `status` 汇总。
4. 每块记录 root、相对/绝对路径、kind、symbol、webpack module/chunk ID、原始行号、UTF-16 offset、JSDoc、依赖 ID、源 hash、embedding model。

## 查询协议

1. API 输入先走 `normalize_api_request`：支持 JSON 对象和自由文本，抽取 method/path/host/字段/symbol/module；多方法不确定时不推断。
2. `resolve_api` 并行使用 API FTS、精确字段、候选模块检索及可用的向量预筛；显式 method/path/host/module/symbol/字段是硬过滤，动态路径模板可匹配具体段值，候选保留源码 hash、行号和证据。
3. `get_api` 回取原始接口调用证据；跨模块时再用 `get_module` 和 `refs` 局部追踪。
4. 模块查询将显式 `symbol`、`module_id`、`path_prefix` 路由到确定性查询；自然语言/标识词进入 FTS5 与可用向量召回。
5. 向量检索按相同 embedding model 批量编码 query，筛选有效源 hash 后计算 cosine Top-K。
6. 模块结果按 chunk ID 合并，以 weighted RRF 排序并返回原始定位；不提供模型 reranker，是否增加由 benchmark 决定。

## 成本/扩展边界

- 当前没有独立向量数据库、PostgreSQL 或在线服务依赖。embedding 模型冷启动是主要存储开销；可通过 `--no-embeddings` 运行确定性模式。
- 若有效 chunk 达数万以上并使全量 cosine 成为瓶颈，先测 SQLite vector extension，再决定是否拆分；不能预先引入双库同步负担。
- 用户提出的廉价 Agent 格式化属于可缓存的显示投影，不放在查询热路径，不要求每次查询重复花费模型 token。

## 交付阶段

| 阶段 | 状态 | 交付 |
|---|---|---|
| Phase 1：解析/切片/schema | 已实现首版 | Acorn/Babel AST、文件 hash、SQLite metadata/FTS、测试夹具 |
| Phase 2：向量与增量同步 | 已实现首版 | FastEmbed、SQLite float32、删除/修改同步、可禁用语义层 |
| Phase 3：检索/MCP | 已实现首版 | exact + FTS + vector + RRF；7 个只读 MCP 工具，含 API 输入规范/解析/证据回取 |
| Phase 4：真实语料评测/调参 | 进行中 | 已验证 107 文件索引与接口候选检索；需建立 query/expected chunk benchmark，对比 Recall@K、MRR、延迟与上下文体积 |
| Phase 5：格式 sidecar | 待实现 | Agent 分批读完整原文件，输出独立格式化稿；以源 hash 关联并做 parse/完整性检查 |

## 已知风险

- minified 文件原始行号可能都是 1；同时输出 module ID 和 UTF-16 offset，后续 formatted sidecar 需独立行号空间。
- 模型对代码/中英查询的实际收益必须用目标语料查询集验证，不能用“已有向量命中”代替召回评测。
- 当前镜像索引没有 embedding；精确接口定位已用正/负路径和方法对照验证，中文意图的语义召回及向量排序仍待真实 embedding 查询集评测。
- 大文件和异常 TypeScript 语法可导致解析失败；逐文件状态可见，单文件错误不阻断整库索引。
