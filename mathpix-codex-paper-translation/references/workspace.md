# 文献翻译工作区

默认根目录见 [工作目录](../SKILL.md#工作目录)；用户明确指定其他目录时覆盖。本文件描述布局，脚本通过显式路径运行，不读取浏览器当前项目或自动扫描其他旧成果。

## 初始化

```powershell
python -X utf8 SKILL/scripts/paper_workspace.py init --root WORKSPACE
```

将`SKILL`和`WORKSPACE`替换为实际路径；含空格或中文时给完整路径加引号。初始化不要求PDF、凭据、PyMuPDF、TeX Live或网络，只使用Python标准库。它创建缺失文件，不覆盖已有说明、AGENTS、目录表或配置；目标路径冲突、工作区标识不符或子目录链接跳出根目录时停止并说明。

```text
WORKSPACE/
  README.md                  给用户的目录说明
  AGENTS.md                  在该目录工作的Codex启动说明
  workspace.json             工作区类型、UUID与相对目录布局，无凭据
  catalog.csv                全部任务索引，UTF-8 BOM，可用Excel查看
  inbox/                     用户放置的待译原文；也接受外部PDF路径
  runs/<时间戳-随机ID>/       每次独立任务
    run.json
    source/original.pdf      经过哈希检查的原文副本
    figures/
    ocr/
    translation/
    project/
    qa/
    delivery/
  deliveries/index.md        完成品入口，链接到各RUN的delivery目录
  文献原文与译文/<中文题名>/    <原文题名>.pdf 和 <中文题名>.pdf
  glossary/                  可选的跨论文术语参考
```

目录存在不代表初始化完成，读取`workspace.json`确认类型和UUID；反复初始化保留相同UUID和已有文件。原始文件不移动；不因目录里有PDF就自动上传、调用模型或恢复旧任务。

## 新论文与续作

```powershell
python -X utf8 SKILL/scripts/paper_artifacts.py init --pdf SOURCE.pdf --workspace WORKSPACE
```

新任务总是创建新RUN，即使已有同源哈希的完成品。工作区模式会保存`source/original.pdf`，校验原件与副本的SHA-256并量测页面，再登记`workspace_id`、源文件名、原件位置和创建时间。后续OCR、裁图和来源核对应使用这个副本。既有`--output-root`独立模式保持兼容，但默认工作流使用`--workspace`。

用户明确说续作/修订时，读取指定RUN的`run.json`和供应商提交/响应记录，再恢复该任务；未指定是哪一个且存在多个候选时才询问。不得仅为重新生成索引而调用Mathpix、OpenAI或重新翻译已校验的单元。

共享`glossary/`里的内容只是术语候选，需检查本篇语境后复制到本RUN并绑定哈希。原始响应、最终术语表和全部质量证据始终留在各自RUN里；无需为初始化生成虚构术语或导入旧成品。

## 更新任务目录与完成品入口

```powershell
python -X utf8 SKILL/scripts/paper_workspace.py index --root WORKSPACE
```

新RUN登记时自动刷新一次；阶段变化、完成和中断时代理显式刷新。它从`runs/*/run.json`读取已记录状态，重写生成文件`catalog.csv`和`deliveries/index.md`，不修改任何RUN。损坏、不属于此工作区或来源目录不一致的记录在`skipped`中报告，不静默修复。

只在实际完成Skill全部验收后由代理设置`run.json`中的`final_ready=true`，索引才列入完成品入口。索引显示状态不是新的质量结论；检查仍以对应源/TeX/PDF哈希和报告为依据。

验收时在 `run.json` 写入原文题名 `paper_title`、中文题名 `paper_title_zh`、相对 RUN 的成品路径 `final_pdf` 和验收哈希 `final_pdf_sha256`。以两份 PDF 的题名页为准。书籍节选在中文题名中标出章节，并用稳定的 `paper_scope` 记录范围（如 `chapters 9, 11, 12`）。

`index` 自动将 `source/original.pdf` 与已验收的 `final_pdf` 复制到 `文献原文与译文/<中文题名>/`，分别命名为 `<原文题名>.pdf` 和 `<中文题名>.pdf`。Windows 禁用标点使用对应的全角符号。同一原文、同一翻译范围有多次验收时，选用最新验收版。命令结果的 `pdf_pairs` 显示缺失的题名和归档错误；交付前处理本篇对应条目。零散旧记录的题名和成品定位可补在 `deliveries/pdf_titles.json`（按 RUN ID 索引），生成的 `deliveries/pdf_pairs.json` 保存实际文件名与 SHA-256。

完整交付包、术语表和检查报告保存在对应 `runs/<RUN>/delivery/` 及 `qa/`。交付 ZIP 按本 RUN 的文件清单打包。凭据使用用户指定的外部位置。
