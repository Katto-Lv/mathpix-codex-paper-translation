# OpenAI Responses API 翻译与恢复

新 RUN 默认按待译目标分档。普通正文、数值、图表标题由 `gpt-6.2-sol / low` 翻译，目标内的 TeX 数学表达式由 `gpt-6.1-terra / xhigh` 处理。数字、交叉引用、排版命令和只读上下文中的公式不改变首轮档位。含公式的图注、表题按公式段处理。回填校验失败时只将对应 ID 单独交给 `gpt-6.1-terra / max` 一次。账号实际调用结果见本 RUN 的探测和响应记录。使用前请核对[可用模型](https://developers.openai.com/api/docs/models/)，预设标识不保证对所有账号开放。

## 请求及认证

仅调用 `POST https://api.openai.com/v1/responses`，使用 `Authorization: Bearer`。脚本从进程环境 `OPENAI_API_KEY` 或用户明确指定的 RUN 外纯文本文件读取 key；不接收命令行明文 key，不修改永久环境变量，不跟随重定向。网络代理可通过调用进程的标准 `HTTPS_PROXY` 提供，禁止为本任务擅自改变系统代理或在请求目标中使用第三方 API 中转地址。

每个请求根据本批实际用途设置 `model` 和 `reasoning.effort`，同时提交 `max_output_tokens`、`store:false`、独立 `instructions` 和论文单元 `input`。批量译文使用严格 JSON Schema，返回 `translations:[{id,text}]`。认证凭据仅用于 HTTP 请求头。[Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)

运行 `openai_translate.py probe --output RUN/translation/probe-v1` 默认发起两次探测，各用一段普通文字或含公式的学术句，结果分别保存在 `plain/`、`math/`。翻译入口按本篇实际出现的首轮档位核对探测结果。若仅需探测单档，可用 `probe --model MODEL --thinking LEVEL --output RUN/translation/probe-NAME`。默认探测预算为 4096 输出 token，翻译预算为 32768。Terra `max` 在实际返修时核对返回模型及思考档位。

## 来源绑定与恢复

`translate --input UNITS.json --glossary GLOSSARY.json --output RUN/translation/openai-v1` 使用与旧单元计划兼容的 `units:[{id,source,protected?,tokens?}]`。`source`、`protected` 与 `tokens` 必须先证明可逆。新 RUN 默认按语义组批并从 3 个在途请求开始，稳定后试 4 个。`--batch-size` 可指定额外的单元数软上限，`--workers 1..4` 可固定并发。旧 RUN 续作保留原分批和请求绑定。每个输出目录锁定源计划、词表、提示词、模型与思考配置哈希；不复用其他论文或不同配置的缓存。

`request-plan.json` 登记首轮批次和档位，`responses/` 逐次保存 `request_role`（`plain`、`math` 或 `repair`）、请求模型及档位、响应 ID、实际返回模型、用量与哈希。单元收据记录最终成功的实际配置。缺项、重复 ID、无效译文和标记顺序错误按来源 ID 定位。保留可独立校验的同批单元，整份回复无法解析时逐个返修受影响的源 ID。返修仍未通过时在 `state.json` 保留待处理单元和原因。

本篇明确指定单一模型与档位时，使用 `--model MODEL --thinking LEVEL`，包括返修在内均采用该配置。续作优先读取既有输出清单已绑定的模型、思考档位和请求参数。已保存的后台响应按原请求的模型与档位取回。

默认使用 [后台模式](https://developers.openai.com/api/docs/guides/background)（`background:true, store:false`）。一旦服务返回响应ID，立即保存 `background_pending` 事件；随后每3秒用GET查询，最长等待1800秒。`--timeout` 是单次网络请求超时，适合最高思考可能持续数分钟的任务。后台轮询涉及服务端暂存，请先核对数据处理要求。可显式 `--no-background` 使用前台方式。

同一RUN重复命令会恢复已校验单元，不重发已收到的有效响应。已保存后台ID时，恢复使用GET查询原响应，不能因查询出错而新建POST。缺少响应ID的网络结果未知或调用时进程中断时，先检查事件和状态，不自动重发；在确定重试已获得授权且可能重复计费可接受时，显式 `--retry-uncertain`。401/403/404及额度不足直接保存并停止；尚未取得响应ID的429/5xx最多有限重试。远端错误正文可能回显秘密，只保存HTTP状态及经过限制的错误代码。

`manifest.json`、`responses/`、`units/`、`state.json` 和 `translations.json` 是来源与结构证据，不证明语义或排版验收。最高思考参数不能替代逐节语义核对。

## 旧后端

旧 `vertex_translate.py` 与 `vertex-api.md` 保留以支持明确指定的旧RUN续作；新任务默认不读取旧Google服务账号。切换后端须使用新输出版本并分别保留实际来源。
