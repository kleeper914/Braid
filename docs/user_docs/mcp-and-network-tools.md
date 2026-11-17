# MCP 与网络工具：Agent 如何安全地接触外部世界

这篇文档讲 Braid 的外部能力层：MCP 服务器（本地进程与远程服务）和两个网络工具（`webfetch`、`websearch`）。读完之后应当能回答三个问题：

1. 一次「让模型查一下这个网页」的请求，在进程里经过了哪些环节；
2. MCP 的两种传输在协议层差在哪，客户端必须做对什么；
3. 外部内容为什么不可信，代码里用什么办法把这条边界做出来。

文中的文件路径都对应 `packages/` 下的源码，可以直接对照阅读。

---

## 1. 这一层解决什么问题

模型本身只有文本能力。要把「读一个网页」「查一个数据库」「调一个内部工单系统」变成它可以做的事，Harness 需要提供三类东西：

| 需要 | Braid 的做法 |
|---|---|
| 发现外部工具有哪些、参数是什么 | MCP 的 `tools/list`，工具名统一成 `mcp__<服务器>__<工具>` |
| 执行并把结果变回模型能读的内容 | MCP 的 `tools/call`，结果映射成文本与图片内容块 |
| 控制「能不能做」「做到什么程度」 | 连接前的信任确认、调用前的权限规则、结果上的不可信标注 |

网络工具走的是同一套控制：它们也是工具，也进权限判定，也有固定的名字与参数。

```mermaid
flowchart LR
    subgraph Model["模型"]
        M["工具调用请求<br/>webfetch / websearch / mcp__server__tool"]
    end
    subgraph Loop["Agent 循环"]
        P["before_tool_call<br/>权限判定"]
        E["tool.execute"]
    end
    subgraph Ext["外部世界"]
        H["HTTP 服务器<br/>网页 / 搜索 API"]
        S["本地 MCP 子进程"]
        R["远程 MCP 服务<br/>Streamable HTTP"]
    end

    M --> P
    P -->|allow / ask→批准| E
    P -->|deny| X["is_error 结果<br/>模型收到拒绝原因"]
    E --> H
    E --> S
    E --> R
    H --> W["&lt;untrusted-content&gt;<br/>包裹后的文本"]
    S --> W
    R --> W
    W --> M
```

三个外部来源的结果都经过同一道包裹，再回到模型上下文。这条回路是本文的主线。

## 2. MCP 协议层：JSON-RPC 加一条生命周期

MCP 用 JSON-RPC 2.0 表达三种消息：

| 消息 | 形状 | 语义 |
|---|---|---|
| 请求 | 有 `id` 与 `method` | 等一个响应 |
| 通知 | 只有 `method` | 发完即忘 |
| 响应 | 有 `id`，`result` 与 `error` 二选一 | 配回某个请求 |

连接建立有一条固定顺序，写在 `braid_mcp/client.py` 的 `connect()` 里：

```text
客户端                          服务端
  │  initialize（协议版本、能力、身份） │
  │ ────────────────────────────────► │
  │ ◄──────────────────────────────── │  选一个双方都支持的版本，给出能力
  │  notifications/initialized        │  告诉服务端「可以开始用了」
  │ ────────────────────────────────► │
  │  tools/list / tools/call / ping   │
```

`initialize` 不能被取消：握手没有退路，只能等结果或超时。这条规则写在 `_PendingRequest.cancellable` 上，协议版本不被支持时客户端直接失败，不会带着一个不认识的版本继续跑。

服务端可以在任何时候发 `notifications/tools/list_changed`。客户端重新拉一次工具列表，把变化同步给模型（下一节的时序图里有这一步）。

## 3. 两种传输的线格式

同一个协议跑在两种完全不同的管道上。

| 维度 | stdio | Streamable HTTP |
|---|---|---|
| 谁发起 | 客户端启动子进程 | 客户端连一个 URL |
| 分帧 | 一行一个 JSON，`\n` 结尾 | 一个 HTTP 请求一条消息 |
| 响应怎么来 | 子进程 stdout | POST 的响应体（JSON 或 SSE 流） |
| 会话状态 | 进程本身 | `Mcp-Session-Id` 请求头 |
| 服务端主动消息 | 直接写 stdout | 单独开一条 GET 的 SSE 监听流 |
| 关闭 | 关 stdin → SIGTERM → SIGKILL 整个进程组 | `DELETE` 结束会话 |
| 版本协商的落地 | 只在消息体里 | 还要放进 `MCP-Protocol-Version` 请求头 |

三条容易写错的地方：

1. **`Accept` 必须同时列出 `application/json` 与 `text/event-stream`**。少写一个，服务端要么拒绝，要么按另一种格式回，客户端就卡在「等一个不会来的响应」上。
2. **POST 的响应可能是流，而且流可能不马上关**。所以 `send` 只等到响应头，响应体交给后台任务读（`StreamableHttpTransport._read_body`）。
3. **会话失效返回 404，不是一个普通错误**。规范要求客户端重新 `initialize`。传输层抛 `McpSessionExpiredError`，连接对象关掉旧连接、重连、把这次调用重试一次。

## 4. 一次远程工具调用的完整路径

下面的时序把权限、传输、结果处理串在一起。场景是模型要调一个远程 MCP 服务器的 `search_issues`。

```mermaid
sequenceDiagram
    participant U as 用户
    participant L as Agent 循环
    participant PE as 权限引擎
    participant RT as McpServerConnection
    participant T as StreamableHttpTransport
    participant S as 远程 MCP 服务

    U->>L: "看一下 #42 这个工单"
    L->>L: 模型请求，工具表里有 mcp__tracker__search_issues
    L->>PE: before_tool_call(工具名, 参数)
    PE-->>L: allow（规则允许）或 ask（等用户批准）
    L->>RT: execute(参数, 取消令牌)
    RT->>T: POST tools/call + 会话头 + 协议版本头
    T->>S: HTTP POST
    S-->>T: 200 text/event-stream
    T-->>T: 后台读流，解析 data 帧
    T-->>RT: JSON-RPC 响应
    RT-->>L: AgentToolResult（文本包进 untrusted-content）
    L->>L: 结果进转录，下一回合模型看到内容
    L-->>U: 最终回答
```

权限判定发生在工具执行之前，取消令牌一路传到 HTTP 请求。用户按 Ctrl+C 时，`_post_once` 的 20ms 轮询会取消那次请求并抛 `McpAbortError`，不必等满超时。

## 5. OAuth 2.1：远程服务器的授权

远程 MCP 服务器通常要求 `Authorization: Bearer <token>`。令牌从哪来，规范给了一条固定的发现链：

```mermaid
sequenceDiagram
    participant C as braid（登录命令）
    participant R as MCP 服务器
    participant A as 授权服务器
    participant B as 浏览器

    C->>R: GET /.well-known/oauth-protected-resource
    R-->>C: authorization_servers: ["https://as.example.com"]
    C->>A: GET /.well-known/oauth-authorization-server
    A-->>C: 授权端点、令牌端点、注册端点、支持的 PKCE 方法
    C->>A: POST 注册（redirect_uris、token_endpoint_auth_method=none）
    A-->>C: client_id（可选 client_secret）
    C->>C: 生成 code_verifier 与 S256 challenge
    C->>B: 打开授权地址（含 state、resource、challenge）
    B->>A: 用户同意
    A->>C: 302 到 127.0.0.1 的回调，带 code 与 state
    C->>A: POST 令牌端点（code + verifier + resource）
    A-->>C: access_token、refresh_token、expires_in
    C->>C: 写 ~/.braid/agent/mcp_oauth.json（0600）
```

三个安全要点，代码里都落实了：

**PKCE 是必选。** 客户端跑在用户机器上，没有可以保住的 `client_secret`。没有 PKCE 时，同机的另一个程序截获授权码就能换令牌。S256 让截获的授权码失效。

**`resource` 必须带。** 它告诉授权服务器这张票是给哪个 MCP 服务器的（RFC 8707）。不带的话，一个服务器拿到的令牌可能被拿去访问另一个服务。

**回调走回环地址。** 授权码只能被这台机器上的进程收到，不需要自定义 URL scheme。`commands/mcp.py` 的 `_CallbackServer` 监听 `127.0.0.1` 的随机端口，路径 `/callback`，并且校验 `state`。

令牌的日常使用在 `OAuthTokenProvider` 里：过期前 60 秒就开始刷新，刷新失败返回 `None`，传输层在 401 上再试一次，仍旧失败就把「运行 braid mcp login」写进错误文本。

## 6. 网络工具的设计

### 6.1 `webfetch`

一次抓取分四步：校验目标、抓取、转换、缓存。

**校验**（`network/urls.py`）。只允许 `http`/`https`，不允许 URL 里内嵌用户名密码，主机不能是回环、私有网段、链路本地地址或单标签主机名。链路本地（`169.254.0.0/16`）永远拒绝，配置开关也不放开：云环境的元数据服务就在这一段，读到的就是实例凭证。

**重定向逐跳校验**。`httpx` 的 `follow_redirects=True` 会带着同一个客户端一路跟下去，中间每一跳的主机都不会再过一遍判定。允许列表里的主机跳到元数据地址，是 SSRF 的常见形状。因此工具自己处理重定向：最多 5 跳，每跳重新调用 `parse_target`。

**转换**。HTML 用标准库 `html.parser` 转成 Markdown 风格的文本：丢掉 `script`/`style`，块级元素变换行，`<li>` 变 `- `，`<pre>` 保留原始换行，`<title>` 变标题。纯文本与 JSON 原样返回，其他类型直接报错。

**缓存**。TTL 与容量双上限的 LRU。只限条数，长会话会不停返回陈旧内容；只限时间，循环抓取能在一分钟内把内存吃满。命中时结果里写「这是缓存内容」。

### 6.2 `websearch`

三个 provider，接口一样，能力与代价不同：

| provider | 需要什么 | 说明 |
|---|---|---|
| `bing` | 无 | 走 RSS 输出，默认选项 |
| `tavily` | `TAVILY_API_KEY` | JSON 接口，正文片段更长 |
| `brave` | `BRAVE_API_KEY` | JSON 接口，摘要质量较好 |

搜索只负责把问题变成候选链接，正文由 `webfetch` 取。provider 的差异不会传导到模型的用法上。

## 7. 安全模型：三层加一条标注

| 层 | 回答的问题 | 实现位置 | 失败时的行为 |
|---|---|---|---|
| 信任确认 | 这个外部程序或远程服务能不能连 | `mcp/trust.py`、`cli.py:_mcp_trust_gate` | 未确认就不连接，stderr 说明怎么确认 |
| 权限规则 | 这次调用要不要问用户 | `permissions/engine.py` | `ask` 在没有批准通道时按拒绝处理 |
| 沙箱 | 放行之后最多能做到什么 | `sandbox/`（只覆盖 `bash`） | 后端不可用时拒绝启动 |
| 内容标注 | 这段文字是谁说的 | `untrusted.py` | 只标注，不改内容 |

MCP 服务器不在沙箱里：stdlib 的服务器是自己启动的进程，远程服务器根本不在这台机器上。所以「它能不能被连上」必须在连接之前问一次。指纹记录的是连接目标（stdio 的命令与参数、HTTP 的地址与请求头），改一个参数就等于换了一个程序。

网络工具的边界靠权限规则与目标校验：域名规则决定要不要问，URL 校验决定能连哪。

外部内容的标注是这一层里唯一「软」的部分。它不阻止任何事，只告诉模型这段内容的来源。真正的边界在前面三行。

## 8. 用户看到什么

功能最终要落在可观察的行为上。下面这些都是用户能直接看到的东西。

**启动时的服务器状态。** 连接失败的服务器在 stderr 留一行原因，其余照常启动：

```text
braid: MCP 服务器 tracker 连接失败：MCP 服务器要求鉴权（HTTP 401）：Bearer realm="mcp"；先运行 braid mcp login <服务器名> 完成授权
```

**`/mcp` 与 `braid mcp status`。** 前者在会话里看连接状态，后者在命令行看配置与令牌：

```text
MCP 服务器：
·   remote           http  connected  2 个工具
· 工具名形如 mcp__<服务器>__<工具>；断开的服务器会在下次调用时重连
```

```text
MCP 服务器（2 个）：
  local  [stdio] python -c print(1)
    信任：未信任（首次连接会询问）
  remote  [http] https://mcp.example.com/mcp
    信任：已信任
    OAuth：已授权（2026-11-16 20:00 过期）
```

**工具的调用过程。** 模型调 `webfetch` 时，REPL 的工具卡片显示工具名与参数；结果文本以 `<untrusted-content source="webfetch:example.com">` 开头，用户与模型看到的是同一份。

**权限请求。** 需要批准时，REPL 打印目标主机与规则：

```text
权限请求
· 工具 webfetch：命中 default 规则 '*'（ask）（规则 default:*）
· 命中规则 default:*；目标 127.0.0.1（批准后本会话内该主机的其余页面不再询问）
· 允许？[y=一次 / s=本会话 / n=拒绝]
```

选 `s` 之后，同一主机的后续抓取不再询问。选 `n` 时工具以失败结束，卡片行前是一个叉号，模型收到的是带规则名的拒绝原因。RPC 客户端收到的是 `permission_request` 记录，字段里带工具名、参数、原因与可选的批准范围。

**错误文本。** 拒绝与失败都写清下一步：域名被拒时说「在配置 [web] 里设 allow_private_hosts」，令牌缺失时说「运行 braid mcp login」，服务端 404 时说「地址可能写错，或该服务端不支持 Streamable HTTP」。

**会话文件。** 工具声明与结果都在会话 JSONL 里，`/export` 导出的 Markdown 也能看到同样的内容。恢复会话后模型看到的上下文与当时一致。

## 9. 代码地图

| 关心的事 | 去哪读 |
|---|---|
| JSON-RPC 消息形状与错误码 | `braid_mcp/protocol.py` |
| 握手、请求配对、超时、取消、分页 | `braid_mcp/client.py` |
| stdio 的分帧与进程组清理 | `braid_mcp/transports/stdio.py` |
| HTTP 的 SSE、会话头、监听流、401/404 | `braid_mcp/transports/http.py` |
| OAuth 发现、注册、PKCE、令牌存储 | `braid_mcp/oauth.py` |
| MCP 配置的解析与校验 | `mcp/config.py` |
| 工具注册、重连、结果包裹、状态 | `mcp/runtime.py` |
| 授权登录命令与回调服务器 | `commands/mcp.py` |
| 目标校验与重定向 | `network/urls.py` |
| HTML 转文本 | `network/html_text.py` |
| 抓取、缓存、内容类型 | `network/fetch.py`、`network/cache.py` |
| 搜索 provider | `network/search.py` |
| 域名规则与批准记忆 | `permissions/engine.py` |
| 不可信内容包裹 | `untrusted.py` |

## 10. 面试里常被追问的十个问题

**Q1：MCP 和「直接写一个 HTTP 工具」有什么区别？**

MCP 把「发现」也放进了协议。工具名、描述、JSON Schema 由服务端在运行时给出，客户端不需要为新工具改代码。代价是多一层握手与状态管理：连接、会话、取消、工具表变化都要处理。

**Q2：为什么 HTTP 传输的 `send` 不等整个响应？**

服务端可以把响应和后续通知放在同一条 SSE 流里，流在响应之后还可能开着。等整个响应体会把请求方挂住。所以只等到响应头，响应体交给后台任务读，等待响应的是客户端那侧的超时定时器。

**Q3：会话 id 有什么用？丢了会怎样？**

它让服务端把多次请求归到同一个会话。客户端在 initialize 的响应头里拿到它，之后每个请求都带。服务端回收会话后，带旧 id 的请求得到 404；规范要求客户端重新 initialize，代码里对应「关掉连接、重连、重试一次」。

**Q4：为什么 MCP 客户端的 OAuth 一定要 PKCE？**

客户端是公开客户端，没有可以保住的 `client_secret`。授权码在重定向里经过浏览器，同机的恶意程序有机会截获。PKCE 把「截获的授权码」变成废纸：兑换令牌时必须出示只有发起方知道的 verifier。

**Q5：动态客户端注册解决什么问题？**

MCP 客户端事先不知道用户会连哪个服务器，也就不可能预先在每家授权服务器上注册。动态注册让客户端在第一次连接时拿到 `client_id`，用户少一步手工配置。服务器不支持注册时，配置里要显式写 `client_id`。

**Q6：`webfetch` 的 SSRF 防护做到哪一步？**

字面量层面：拒绝回环、私有、链路本地地址与单标签主机名，重定向每跳重新校验，链路本地地址永远拒绝。域名解析到私有地址（DNS rebinding）不在范围内，这一点写在文档里。

**Q7：为什么外部内容只标注不过滤？**

过滤会删掉用户真正需要的事实，而且指令可以换一种写法绕过。标注把「这是谁说的」交给模型判断，同时保留内容。真正的边界是信任确认与工具权限。

**Q8：缓存为什么要两个上限？**

只限条数，长会话会不停返回陈旧内容；只限时间，一个循环抓取的模型能在一分钟内把内存吃满。TTL 管新鲜度，容量管内存。

**Q9：网络工具在 `read-only` 模式下能用吗？**

能。它们不写工作区，所以模式层放行。要不要问用户仍由 `[permission.domains]` 与 `default` 决定，默认是 `ask`。`full` 模式按既有约定把 `ask` 折叠成 `allow`；需要逐次批准就用 `accept-edits` 模式。

**Q10：远端把工具表改了，模型怎么知道？**

服务端发 `notifications/tools/list_changed`，运行时重新拉列表并调整注册表。循环在下一个请求算出声明差异，把撤下的工具写进 `toolsRemoved`，模型就不会再按旧名字调用。

## 11. 局限

1. OAuth 只在本地授权服务器上验证过，没有连过公网授权服务器。
2. 不实现旧版 HTTP+SSE 传输，也不支持断线续传（`Last-Event-ID`）。
3. 不做 `prompts` 与 `resources`。
4. `webfetch` 不执行 JavaScript，不解析 `robots.txt`，不做 DNS rebinding 防护。
5. `tavily` 与 `brave` 只验证了请求形状与解析，没有用真实 Key 跑过。

这些限制在 `docs/learning/051-mcp-http-and-network-tools.md` 的最后一节有同样的记录，改动时两处一起更新。
