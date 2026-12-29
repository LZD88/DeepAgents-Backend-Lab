# DeepAgents 后端实验室

> 专注于 DeepAgents 后端能力的工程实验项目，探索持久化虚拟文件系统、隔离代码执行和可插拔后端协议。

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![DeepAgents](https://img.shields.io/badge/DeepAgents-0.7.18-111827)
![SQLite](https://img.shields.io/badge/SQLite-%E6%8C%81%E4%B9%85%E5%8C%96-003B57?logo=sqlite&logoColor=white)
![OpenSandbox](https://img.shields.io/badge/OpenSandbox-%E9%9A%94%E7%A6%BB%E6%89%A7%E8%A1%8C-7C3AED)

## 项目定位

Agent 系统除了调用大模型，还需要在受控环境中读写文件、执行命令、保存状态，并在不同信任边界之间传递产物。本仓库将这些基础能力拆成规模小、便于检查的后端实验。

本项目与面向实际业务的 `ChipChain-Procurement-Agent` 采购助手配套：先在这里验证方案，再将成熟能力接入具备生命周期管理、可观测性、持久化和安全护栏的多 Agent 应用。

## 功能模块

| 模块 | 主要用途 | 状态保存方式 | 执行隔离 |
| --- | --- | --- | --- |
| `statebackend.py` | 使用内置 `StateBackend` 的最小 DeepAgents 对话示例 | LangGraph 内存检查点 | 否 |
| `sqlitebackend.py` | 基于 SQLite 虚拟文件实现后端协议 | SQLite 文件或内存数据库 | 否 |
| `opensandboxbackend.py` | 将 OpenSandbox 接入 DeepAgents `BaseSandbox` 接口 | 由沙箱生命周期决定 | 是 |
| `opensandbox_test.py` | 验证沙箱、命令、文件和代码解释器的端到端冒烟脚本 | 临时沙箱 | 是 |

## 系统架构

[![DeepAgents 后端架构图，对比内存会话、SQLite 虚拟文件和 OpenSandbox 隔离执行，并展示独立的沙箱验证流程](docs/architecture/backend-lab.png)](docs/architecture/backend-lab.png)

[查看高清大图](docs/architecture/backend-lab.png) · [可编辑 SVG 源图](docs/architecture/backend-lab.svg)

## 工程重点

- 面向协议设计后端，避免 Agent 与某一种具体文件系统绑定。
- 为 LangGraph 工作线程池中的“读取—修改—写入”操作提供线程安全的 SQLite 访问。
- 提供与 DeepAgents 沙箱辅助能力兼容的命令执行和文件传输接口。
- 明确网络访问策略，统一管理沙箱的创建与回收。
- 提供可直接运行的小型示例，便于比较不同后端的取舍。

## 技术栈

项目使用 Python、DeepAgents 和 LangGraph 实现 Agent 后端，使用 SQLite 持久化虚拟文件，通过 OpenSandbox 隔离代码和命令执行。

## 使用手册

本仓库有两条常用操作路径：

| 要验证什么 | 操作顺序 |
| --- | --- |
| 本地文件契约 | 安装依赖 → 运行离线检查 → 核对分页、搜索和文件访问用例 |
| 真实虚拟机 | 启动 VirtualBox/OpenSandbox → 运行实机验收 → 核对分页、命令限时和回收报告 |

安装与命令见下方[快速开始](#快速开始)和[真实虚拟机验收](#真实虚拟机验收)。配置方式、报告字段和 SQLite 示例见[芯链采购平台使用与操作手册 · 后端实验项目](https://github.com/LZD88/ChipChain-Procurement-Agent/blob/main/docs/user-guide/README.md#后端实验项目)。

## 快速开始

```bash
python -m venv .venv
# Windows 激活环境：.venv\Scripts\activate
# macOS/Linux 激活环境：source .venv/bin/activate
python -m pip install -r requirements.txt
```

将 `.env.example` 复制为 `.env`，只填写所运行示例需要的凭据。

```bash
python statebackend.py
python opensandbox_test.py
python opensandboxbackend.py
```

`SQLiteBackend` 可以在测试或其他 DeepAgents 应用中导入使用：

```python
from sqlitebackend import SQLiteBackend

backend = SQLiteBackend("agent-files.sqlite")
backend.write("/notes/plan.md", "# 执行计划")
```

SQLite 的 `grep` 按路径、行号返回结果，所有命中行的文本合计最多 1 MiB，按 UTF-8 字节计。单行超过 1 MiB 时只读取首次命中附近最多 8 KiB 的预览，并设置 `truncated=True`。普通行放不下时在该行前停止。若命中数或字节数刚好达到上限且没有遗漏，结果仍为完整。需要全文时可根据路径和行号调用 `read`。该预算只约束匹配文本，不包含路径或 Python 对象开销。

### 真实虚拟机验收

先通过采购助手的 `start_web.py` 启动配置好的 VirtualBox/OpenSandbox 环境，再在本仓库根目录运行以下命令。命令从助手的 `.env` 读取沙箱配置，也可以使用本仓库 `.env` 和已设置的环境变量。

```powershell
python opensandbox_vm_check.py --env-file ../ChipChain-Procurement-Agent/.env --output vm-evidence.current.json --signing-key C:\secure\vm-evidence-private.pem
python scripts/verify_vm_evidence.py vm-evidence.current.json
```

脚本使用真实 OpenSandbox 适配器创建一个临时沙箱。它写入固定的 1000 行合成文本，以 64 KiB 响应预算分页并核对全文。随后检查命令达到一秒限时时提前结束，并确认未产生完成标记。脚本退出前发起回收，再独立查询同一个沙箱的终止状态。证据报告带当前 HEAD、UTC 生成时间、分页与限时结果、回收状态。JSON 和 detached signature 先写入不可变版本目录，再用一次 `os.replace` 原子切换 `vm-evidence.current.json` 指针；并发验签只会读到完整旧版本或完整新版本，不会读到新 JSON 配旧签名。

开始验收和签名前都会核对 Git 工作区。未提交的修改、已暂存的改动或未跟踪的文件会返回 `git_worktree_dirty`，验收期间切换提交会返回 `git_head_changed`，无法核验会返回 `git_status_unavailable`。这些情况都不会发布新证据或覆盖上次指针。请在干净的工作区重新验收，配置、私钥和报告应放在仓库外或已忽略的位置。

标准输出同时是一份 JSON，记录阶段耗时、字节数、页数、超时状态和回收结果。验收失败返回非零退出码，报告只包含阶段和固定错误码或异常类型。该入口无需模型凭据，GitHub Actions 仍运行离线契约测试。

`verify_vm_evidence.py` 默认只接受最近 24 小时内、schema v2 的通过证据，并逐项检查完整提交 SHA、`cleanup.status=confirmed`、分页/限时验收、禁止凭据字段、`evidenceSha256` 和 Ed25519 detached signature。可用 `--max-age-seconds` 调整新鲜度窗口，但提交一致、摘要和签名不能放宽。校验失败会列出中文原因并返回非零；重新运行真实验收，不能修改旧 JSON 伪造结果。指针、版本目录、证据 JSON 和 `.sig` 默认被 `.gitignore` 排除，上传前仍需人工确认不含内部信息。

仓库提交的 `keys/vm-evidence-public.pem` 是默认验签公钥。首次初始化或轮换时运行：

```powershell
python scripts/generate_vm_evidence_keypair.py --private-key C:\secure\vm-evidence-private.pem --public-key keys/vm-evidence-public.pem
```

生成器默认拒绝覆盖已有密钥，避免误操作轮换信任根。确需轮换时必须显式加 `--force`，并保留旧公钥用于校验历史证据。私钥只能保存在本机安全目录或密钥管理器；可通过 `--signing-key` 传入，也可把 PEM 放入 `VM_EVIDENCE_PRIVATE_KEY` 环境变量。公钥可以提交。发布时从 `.vm-evidence.current.bundles/<版本>/` 同时上传 `evidence.json` 和 `evidence.json.sig`，并使用 `--public-key` 指向该版本受信任公钥；本地也可以直接验签 `vm-evidence.current.json` 指针。缺少签名、错误公钥、摘要或任意字段被修改都会校验失败。

常见处理：`commitSha` 不一致说明验收后又改过代码，需要在新提交上重新跑 VM；证据已过期对应重新生成；`cleanup.status` 或回收错误要求先在虚拟机侧确认临时沙箱已终止，再执行下一轮；`敏感字段` 或 `疑似凭据值` 时删除该证据并检查生成参数和 `.env`；签名失败时检查公钥版本、签名文件是否同时上传以及私钥是否对应。

2026 年 12 月 2 日在本工作区虚拟机上连续运行两次，均完整读回 108,999 字节、1000 行，分为两页。设置一秒命令限时后，两次返回码均为 `-1`，包含 SDK 与网络开销的实测返回时间约为 2.05 秒。两次均通过管理接口的 `404` 响应确认自建沙箱已回收。分页检查分别耗时 5.02 和 4.44 秒。

## 安全说明

不要提交 `.env` 文件或 API 密钥。OpenSandbox 示例通过 `SANDBOX_DOMAIN` 指定服务地址，默认值为 `http://127.0.0.1:18080`，并要求配置 `SANDBOX_API_KEY`，代码中不嵌入凭据。本工作区已有的 VirtualBox/OpenSandbox 虚拟机由同级采购助手项目的 `start_web.py` 管理，请先运行该启动器。本实验项目不安装或启动 Docker Desktop，也不自行启动沙箱服务。

## 受限的宿主文件交换

`upload_file_from_local` 只从 `LAB_IMPORT_ROOT` 读取文件；`download_file_to_local` 只向 `LAB_EXPORT_ROOT` 写入文件。默认目录分别为本仓库内的 `agent_workspace/imports` 和 `agent_workspace/exports`。工具接收相对于对应目录的路径，也允许使用已经位于该目录内的绝对路径。例如，将人工选定的 CSV 放入 `agent_workspace/imports/input.csv`，让工具把 `input.csv` 上传到 `/tmp/input.csv`；生成的结果可通过 `report/result.csv` 保存到导出目录。

这些边界由宿主程序强制执行，不依赖模型是否遵守提示词：

- 拒绝父目录穿越、目录外路径、Windows 盘符相对路径、备用数据流、保留设备名、符号链接和重解析点；已有的硬链接文件同样会被拒绝。
- 禁止传输 `.env*`、`.ssh`、`.aws`、`.netrc`、`.npmrc`、私钥格式和凭据 JSON 文件等敏感位置或名称。这是基于名称的保护，不能保证任意业务文件都不含敏感内容，导入文件仍需由操作者选择。
- 单文件默认上限为 5 MiB，可通过 `LAB_TRANSFER_MAX_BYTES` 配置；上传采用有界读取，下载在超过上限时停止读取远端字节流。
- 默认不覆盖已有导出文件。只有操作者设置 `LAB_ALLOW_OVERWRITE=true` 才允许替换，模型不能修改该配置。新文件采用独占创建；明确允许的替换使用同目录临时文件和原子替换。

请使用仅运行实验的用户可写的私有目录，不要把用户主目录或仓库根目录作为传输根目录。链接检查可以拒绝已有的越界路径，但无法在恶意本地进程并发替换父目录时提供操作系统级隔离。面对不受信任的本地用户，需要配合独立系统账号和目录权限。主采购项目的文件传输链路与本实验相互独立。

## 资源回收与执行限制

`opensandboxbackend.py` 和真实冒烟脚本在清理时只销毁各自创建的沙箱，随后关闭本地 HTTP 资源。模型构造失败、运行异常、Ctrl+C 和正常退出对话都使用同一套清理流程。远端清理失败会明确报告，服务端 TTL 作为兜底；进程被强制终止后无法保证立即完成清理。

`SANDBOX_TIMEOUT_SECONDS` 默认为 600 秒，`SANDBOX_COMMAND_TIMEOUT_SECONDS` 默认为 120 秒。命令超时必须是 1–1800 秒的有限值。`SANDBOX_OUTPUT_MAX_BYTES` 默认为 64 KiB；返回内容超限时会被截断并标记 `truncated=True`，未知完成码按非零状态返回。SDK 会先接收到远端执行对象，适配器再截断其中的日志，因此这里限制的是适配器返回量，不能保证远端进程不会产生更多日志。

文件协议通过仓库内的 `sandbox_file_helper.py` 执行，并使用独立、完整的 JSON 消息封装。用户路径、文本和本地编译的 include-glob 表达式都作为 Base64 编码的数据传入，不会拼接为 Shell 或 Python 源码。辅助脚本只使用远端 Python 标准库。序列化后的 UTF-8 消息采用配置的响应预算，默认 64 KiB，并在发送前完成大小限制；消息格式错误或传输截断都会返回明确的协议错误。普通 `execute()` 保留原有的日志上限与超时行为。

| 操作 | 限制与后续读取方式 |
| --- | --- |
| `read(path, offset=0, limit=2000, *, expected_version=None)` | 返回响应预算内的完整行，以及 `start_line`、`end_line`、`total_lines`、`next_offset` 和内容版本 `file_version`。续读时把上一页的 `next_offset` 和 `file_version` 分别传给 `offset` 和 `expected_version`。版本变更时从第一页重读。偏移量从 0 开始，`next_offset=None` 表示读完。 |
| 超长行或二进制读取 | 单行无法容纳、文本不是 UTF-8，或文件超过字节上限时，返回大小受限的明确错误，不会把半行内容当作成功结果。为统计总行数，扫描过程也可能因请求窗口之外的超长行而拒绝读取。 |
| `grep` | 按字面文本搜索，同时受 `max_count` 和序列化响应字节数限制。发现额外一条匹配时标记 `truncated=True`；恰好达到数量上限且没有遗漏时仍视为完整结果。单条匹配行无法容纳时返回明确错误，不返回部分成功结果。跳过二进制文件；文本文件或单行超限时明确报错。 |
| `ls` / `glob` | 对应 SDK 结果类型没有截断或续读字段。结果集合或单个条目无法容纳时，返回大小受限的错误，提示缩小目录或匹配范围，不会静默返回不完整列表。 |
| `write` / `edit` | 写入内容和编辑后的文件均受文件字节上限约束，默认 5 MiB。辅助脚本内联请求数据，包括路径、搜索模式和替换文本，上限为 32 KiB，以限制 Shell 调用大小；更大的替换需拆分为较小编辑。修改前检查确认响应是否可容纳；修改后若传输失败，会提示先检查文件再重试，不自动重试写入或编辑。 |

`aread` 支持同样的版本参数。OpenSandbox 对原始 UTF-8 内容计算 SHA-256，返回文本仍统一使用 LF 换行。DeepAgents 内置 `read_file` 沿用原接口，连续分页要由调用方主动传入版本。

同一沙箱内的文件编辑从读取到原子替换持有跨进程锁。同步与异步编辑发生冲突时，后到的调用会收到提示，重新读取文件后可重试。

远端递归深度上限为 128 层，不进入符号链接目录；长时间遍历仍受普通命令超时约束。文件辅助脚本不会改变独立的宿主导入/导出目录、链接拒绝、文件大小和覆盖策略。

异步方法使用同一辅助脚本和有限超时。Python 无法强制停止已在线程中运行的同步 SDK 调用，因此超时的修改操作会报告结果未知，重试前必须检查实际文件；远端命令仍接收已配置的有限服务端超时。

## SQLite 搜索与接口契约验证

SQLite 的 `read` 和 `aread` 也支持 `expected_version`。连续读取时传入上一页的 `next_offset` 与 `file_version`。首次读取在同一个 SQLite 快照里按 32 KiB 分块计算 SHA-256 和行数，同时记录稀疏行索引。每个连接最多缓存 16 份索引，续页从目标行之前的检查点读取。同连接写入或其他连接提交后，下一次读取会重建索引。版本不同将提示从第一页重读。已有 SQLite 文件无需迁移。返回内容所占内存仍与所选行的长度相关，纯空白文件按 DeepAgents 约定保留原文。

SQLite 的列表和 glob 查询只读取元数据。精确文件使用主键查询；目录后代使用二进制排序下的半开区间 `[directory + '/', directory + '0')`，因此 `/notes` 不会包含 `/notes2`，Unicode 目录名也遵循同样规则。元数据默认按路径游标分批读取，每批 256 条，可通过 `metadata_batch_size` 配置为 1–4096。Grep 先按目录和 glob 筛选，再按路径顺序分批读取正文。每批最多 256 个文件，且不超过元数据批大小。按文件记录的字节数累计，超过 1 MiB 时另起一批，单个超限文件独立读取。确认匹配被截断后不再请求下一批。Glob 只保留匹配项的元数据，用于按修改时间排序；返回结果和列表所需的内存仍与输出规模成正比。

在 UTF-8 数据库中，`glob("notes/*.txt")` 和 `grep("needle", "/", "notes/*.txt")` 会根据通配模式开头的固定目录筛选候选路径，再按原搜索根目录执行 SDK 匹配。Windows 下保留大小写和路径分隔符的匹配规则。10 万个无关文件、12 个目标文件的测试中，前者执行 1 次 SQL，后者执行 2 次。没有固定目录的 `*.txt`、`**/*.txt` 仍需遍历搜索范围内的元数据。

搜索在元数据分页和正文读取之间释放连接锁。并发创建或编辑时，只尽力保证逐文件读取，不承诺跨文件快照；新插入且排序位于当前路径游标之前的文件，可能不会出现在本次搜索中。`BEGIN IMMEDIATE` 配合 WAL 和 5 秒忙等待超时，保护独立 SQLite 连接之间的“读取—修改—写入”。使用后调用 `close()`，或使用 `with SQLiteBackend(path) as backend:`。同一数据库中的文件仍然共享，需要隔离时应选择不同数据库。查询计划和独立环境下的 100,000 条路径测量结果见 [后端完整性验证记录](docs/backend-integrity-validation.md)。

三种后端共同验证读取、分页读取、编辑歧义、替换次数、列表、glob 和 grep 契约。写入生命周期有所不同：State 和 OpenSandbox 支持覆盖，而本 SQLite 实现的 `write` 只允许创建，后续修改使用 `edit`。State 在真实 LangGraph 图中测试；OpenSandbox 适配器使用模拟传输，将实际受信任的 Python 文件辅助脚本载荷直接运行在临时目录上。这验证的是适配器和协议行为，不代表已验证远端网络、POSIX Shell 执行或真实虚拟机集成。

在仓库根目录运行离线检查：

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
python -m compileall -q file_transfer.py sandbox_config.py sandbox_file_helper.py opensandboxbackend.py opensandbox_test.py opensandbox_vm_check.py sqlitebackend.py statebackend.py
```

GitHub Actions 在推送和拉取请求时，使用 Linux/Windows 与 Python 3.11/3.12 运行上述离线检查，无需模型、沙箱或仓库密钥。连接已配置的虚拟机后，可手动运行 `opensandbox_vm_check.py` 验证适配器，或运行 `opensandbox_test.py` 体验 SDK 的代码解释器。如果 Windows 运行账号没有创建符号链接的权限，对应系统测试会跳过，重解析点和实际硬链接仍由独立测试覆盖。

迁移只涉及配置和 SQLite WAL 文件，不重写已存储的文件记录。数据库打开时，请将 SQLite 数据库、`-wal` 和 `-shm` 文件作为整体保留；复制备份前先关闭所有连接。回滚可继续使用同一数据库结构；已部署应用不要将受限传输工具替换为不受限制的工具。
