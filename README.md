# 论文 PDF 中文翻译与 TeX 排版

一个用于 Codex 的论文翻译技能。输入英文论文 PDF，由 Codex 协调 Mathpix 识别、OpenAI 分段翻译和本地 XeLaTeX 排版，输出中文 PDF、可编辑的 TeX 工程、原图裁片和校对记录。

**[下载最新版 ZIP](https://github.com/Katto-Lv/mathpix-codex-paper-translation/releases/latest/download/mathpix-codex-paper-translation.zip)**　·　[版本记录](https://github.com/Katto-Lv/mathpix-codex-paper-translation/releases)　·　[技能说明](mathpix-codex-paper-translation/SKILL.md)

## 安装

1. 下载上方 ZIP 并解压。找到直接包含 `SKILL.md` 的 `mathpix-codex-paper-translation` 文件夹。
2. 将整个文件夹放进下表中的一个目录。已有同名版本时先备份，避免覆盖自己的设置。

   | 安装范围 | 存放目录 |
   | --- | --- |
   | Windows 当前用户 | `%USERPROFILE%\.agents\skills\` |
   | macOS / Linux 当前用户 | `~/.agents/skills/` |
   | 仅当前项目 | 项目根目录下的 `.agents/skills/` |

3. 在 Codex 中打开项目，输入 `$mathpix-codex-paper-translation`。如未显示，重启 Codex，检查目录是否多套了一层。详见 [Codex Skills 文档](https://developers.openai.com/codex/skills/)。

也可以把这段话发给 Codex 安装。

> 请使用 skill-installer 从 https://github.com/Katto-Lv/mathpix-codex-paper-translation/tree/main/mathpix-codex-paper-translation 安装这个技能。先检查已有版本，保留本地修改。仅安装，不上传论文或调用付费接口。

## 第一次使用

先准备 Python 3.11 或更高版本。把下面这段话发给 Codex 即可试运行，初始化仅依赖 Python 标准库。

> 使用 $mathpix-codex-paper-translation 在当前项目的 paper-translations 文件夹初始化翻译工作区。只创建目录并检查本地环境，不上传文件，不调用云服务。

完整翻译需要以下配置。

| 阶段 | 需要准备 | 数据去向 |
| --- | --- | --- |
| PDF 读取、裁图与检测 | 在 Codex 使用的 Python 环境中运行 `python -m pip install "PyMuPDF>=1.25"` | 本地脚本处理 |
| OCR 与 TeX 识别 | `MATHPIX_APP_ID`、`MATHPIX_APP_KEY` | Mathpix 接收原始 PDF |
| 翻译与修订 | `OPENAI_API_KEY`，以及可用的模型和思考档位 | OpenAI API 接收待译片段、上下文和术语 |
| 中文排版 | TeX Live，含 `xelatex`、`latexmk`、中文宏包和字体 | 本地编译 |

请自行配置凭据，让运行脚本的进程能读取这些环境变量。也可使用接口说明中的外部凭据文件。**请勿将密钥写入对话、仓库、论文工作区或交付包。** 下载包不附带密钥或额度。模型探测、识别和翻译可能产生费用。操作前请确认有权提交论文，并考虑 Codex 本身的数据处理方式。

将论文放到 `paper-translations/inbox/`，例如 `paper.pdf`。准备好后可以这样说。

> 使用 $mathpix-codex-paper-translation 把 paper-translations/inbox/ 目录下的 paper.pdf 全文译成中文。我允许用 Mathpix 识别和 OpenAI API 翻译，接受相应费用。保留公式编号、原图和文献引用，按原版式排版。交付中文 PDF 和可编辑 TeX 工程，说明哪些页面及术语还需要人工复核。

脚本按普通文字、含公式文字和校验失败的单元分别选择模型。预设配置取决于账号权限。若不可用，可在新任务中指定单一模型和思考档位，详见 [OpenAI 接口与恢复](mathpix-codex-paper-translation/references/openai-api.md)。使用旧版 Vertex 流程时另需 `cryptography` 和用户指定的服务账号，见 [Vertex 接口](mathpix-codex-paper-translation/references/vertex-api.md)。

## 如何查看与续作

- **找译文**　验收后打开 `文献原文与译文/<中文题名>/` 对照阅读。工作区的 `deliveries/index.md` 汇总成品入口。
- **改排版**　每篇任务有独立的 `runs/<任务 ID>/`。在 `project/` 修改 TeX，`qa/` 保存检查记录。识别与翻译有误时需对照原文修正。原图内的英文通常会保留，中文说明放在图注中。
- **中断恢复**　把原任务目录发给 Codex 并明确要求续作。另开任务可能重复计费。请求状态未知时先核查记录。
- **检查质量**　译文长度可能改变页数。图界、术语、公式、语义和实际排版仍需逐项核对。编译成功只表示生成了 PDF。

[目录规范](mathpix-codex-paper-translation/references/workspace.md) · [命令行用法](mathpix-codex-paper-translation/references/local-tools.md) · [Mathpix 接口](mathpix-codex-paper-translation/references/mathpix-api.md) · [术语与缩写](mathpix-codex-paper-translation/references/translation-and-acronyms.md) · [版式与复核](mathpix-codex-paper-translation/references/layout-and-review.md)

## 开发者自检

在仓库根目录或解压目录执行下列命令。测试使用合成输入和模拟响应，无需真实 API 密钥。

```sh
python -m pip install "PyMuPDF>=1.25" cryptography
python -X utf8 -m unittest discover -s mathpix-codex-paper-translation/scripts -p "test_*.py"
```
