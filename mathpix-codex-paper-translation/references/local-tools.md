# 本地工具接口

以下`python`表示本机已确认可用、安装了相应依赖的Python；Windows建议一律加`-X utf8`。将命令中的`SKILL`和`RUN`替换为实际绝对路径，或在shell中定义任务专用变量。不要将示例花括号或假路径原样执行。

## 运行目录

按 [工作目录](../SKILL.md#工作目录) 选择工作区；目录结构和初始化操作见[工作区规范](workspace.md)。

```text
python -X utf8 SKILL/scripts/paper_workspace.py init --root WORKSPACE
python -X utf8 SKILL/scripts/paper_artifacts.py init --pdf SOURCE.pdf --workspace WORKSPACE
```

每次在`WORKSPACE/runs/`生成新的时间戳+随机ID目录，包含`run.json`及`source/ figures/ ocr/ translation/ project/ qa/ delivery/`。源PDF复制为`source/original.pdf`并核对原件/副本SHA-256；`run.json`同时记录原始位置和副本路径。新任务即使源哈希相同也创建新RUN，明确续作时才恢复原RUN。

`run.json`阶段状态由实际执行代理依据证据更新；工具不会自动将它标为最终完成。状态变更后执行`paper_workspace.py index --root WORKSPACE`刷新目录。已有独立项目仍可用`init --pdf SOURCE.pdf --output-root OUTPUTS`保持原接口；这一方式不创建工作区索引，也不复制原PDF。`--workspace`与`--output-root`互斥。下面脚本要求的`--out`/`--build`一般使用尚不存在的版本子目录。

默认初始化在 `run.json` 的 `translation_routing` 登记普通文字、公式文字及返修的模型和档位。若本篇明确使用一个固定档位，执行 `init --model MODEL --thinking LEVEL`，探测时使用同一对参数，`translate --run RUN` 会读取本篇的选择。

## 原页渲染和裁切

```text
python -X utf8 SKILL/scripts/paper_artifacts.py render --pdf SOURCE.pdf --out RUN/source/render-v1 --dpi 160
```

默认渲染全部页，也可用`--pages 4,6`选取1起始页码；必须用图片查看工具真正查看需要审查的原页。默认使用PyMuPDF。可用Poppler作第二渲染器交叉查看，但不能将程序生成图片本身当作已看过。

裁切清单结构（矩形必须由当前原页的目视审查确定，下面仅示意）：

```json
{
  "source_sha256": "在当前原文件上计算的64位SHA-256",
  "figures": [
    {"id": "Fig_01", "page": 4, "rect": [82.0, 54.0, 510.0, 355.0]}
  ]
}
```

矩形以未旋转页左上为原点，单位PDF点，依次为左、上、右、下。边缘应留少量实际需要的空白，不裁掉坐标、图例和子图标记；图号与原文映射另存清单。旋转页需在独立源副本中规范化，并重新绑定哈希和选择坐标。

```text
python -X utf8 SKILL/scripts/paper_artifacts.py crop --pdf SOURCE.pdf --spec RUN/source/crops.json --out RUN/figures/crops-v1
```

输出逐图PDF、源选区与候选图PNG、`crop_manifest.json`。脚本删除区域外文本/图形并处理跨区域栅格，再把结果置于新的单页PDF；在同一变换下比较216 dpi渲染，并检查裁切范围外可提取字符。跨边界路径可能被redaction误删，比较失败将保留候选图并报错，此时实际查看并修正边界；切勿把失败候选当成成品。图形对象或字形可能保留复杂裁切路径，仍需原页与裁图视觉对照。正方形/线框图边界、整页扫描、混合文字和栅格要特别核对。成功报告只表示机械检查通过，视觉状态仍为pending。

## TeX工程编译

先审查新导入的TeX及被引用文件，确认结构/路径符合当前工程。`-no-shell-escape`和保守的文件读写设置可减少风险，但不是完整沙箱，不能代替审查。常规输入使用工程内部相对路径；不要为编译方便全局放宽文件读取限制。

```text
python -X utf8 SKILL/scripts/paper_artifacts.py compile --tex RUN/project/main.tex --build RUN/qa/build-v1 --latexmk TEXLIVE_BIN/latexmk.exe
```

通过检测得到真实`latexmk`路径，不固定为某一年度。脚本使用XeLaTeX、`-norc`、禁用shell escape、停止于错误；设置仅作用于子进程，不安装或更新宏包。新的build路径防止把旧PDF当成刚成功编译的结果。超时或非零退出不能继续宣称编译成功。`compile_report.json`包含TeX/PDF哈希、退出码、越界盒和缺字提示；日志保存在build目录。

源码工程含外部PDF时，使用这个本地多文件流程。需要显示结果时用可用的编辑器工具打开`main.tex`和最终PDF；“打开成功/排队”与“真实编译通过”分别表述。

## 机械检查与实际查看

```text
python -X utf8 SKILL/scripts/paper_artifacts.py inspect --pdf RUN/qa/build-v1/main.pdf --report RUN/qa/layout-v1.json
python -X utf8 SKILL/scripts/paper_artifacts.py render --pdf RUN/qa/build-v1/main.pdf --out RUN/qa/render-v1 --dpi 160
```

`inspect`检测物理页面外的文字绘制、字体嵌入并记录页面数据。它不能发现所有页面内部的文字互相遮挡，也不证明译文正确。需要几何检测时，可用TeX保存位置标签和已知尺寸构造`--objects FILE.json`：

```json
{
  "pdf_sha256": "该次最终PDF的SHA-256",
  "objects": [
    {"id": "figure:1", "page": 4, "rect": [85.0, 55.0, 509.0, 312.0]},
    {"id": "table:1", "page": 7, "rect": [38.0, 100.0, 554.0, 400.0]}
  ]
}
```

只列需要互不重叠的顶层图、表或独立公式框，不能同时列出包含关系的父图和其内部子图。JSON必须绑定同一PDF哈希。检测结果为候选，需要人工判断；未提供框时明确“对象几何未检测”。字号和公式断行是否可读、图是否少了面板、表格是否漏行都要看最终每页。

按页记录实际看过的范围、发现/修复、当前PNG和PDF哈希。所有页真实看过后才改视觉状态；源文件或排版改动后重新编译、渲染并使受影响检查失效。若仅用抽样语义审查，报告样本范围，不得写“全文语义已通过”。

人工查看结果建议写入`RUN/qa/visual-review-v1.json`，由代理在实际看图后填写，而不是让脚本自动批准。例如仅裁图1的部分任务使用：

```json
{
  "schema_version": 1,
  "status": "pending",
  "scope": {"kind": "selected_figures", "figure_ids": ["Fig_01"]},
  "source_pdf_sha256": "当前源文件SHA-256",
  "artifacts": [{"id": "Fig_01", "pdf_sha256": "裁图SHA-256", "render_sha256": "实际查看的PNG哈希"}],
  "observations": [],
  "unresolved": []
}
```

查看后逐项写`observations`中的对象/页码、检查内容、缺陷和修复结果，再将该限定范围状态设为`passed`或`needs_revision`。整篇最终PDF改为`scope.kind=full_document`，列出当前总页数、`pages_reviewed`和每页记录，绑定最终PDF哈希。上述结构只记录人工观察，并不自行证明观察发生过。

`run.json`中的阶段状态使用`pending`、`in_progress`、`partial`、`blocked`、`passed`；同时在`stage_evidence`中记录对应报告相对路径和哈希。只完成图1而尚未清点全篇时，`crops=partial`，并在`stage_scope.crops`说明`Fig_01 only`。不能把限定范围的passed提升为整个阶段通过。只有当前用户要求的阶段及其全部范围均通过，才可把`final_ready`改为true。

## 脚本检查

```text
python -X utf8 -m unittest discover -s SKILL/scripts -p "test_*.py" -v
```

这些测试使用临时合成文件和模拟网络，不调用付费接口。它们验证脚本行为，不能证明当前Mathpix/OpenAI账号或模型可用，也不能证明未来论文已经完成。

## 默认OpenAI翻译

凭据通过 `OPENAI_API_KEY` 或位于RUN外的 `--api-key-file` 提供，不把真实key写入命令。

```text
python -X utf8 SKILL/scripts/openai_translate.py probe --output RUN/translation/probe-v1
python -X utf8 SKILL/scripts/openai_translate.py plan --run RUN --lexicon RUN/qa/lexicon.json
python -X utf8 SKILL/scripts/openai_translate.py translate --run RUN
```

默认探测 Sol `low` 与 Terra `xhigh` 两个首轮配置。翻译时普通正文和图表标题用 Sol `low`，含公式的目标用 Terra `xhigh`，只对回填失败的单元逐一使用 Terra `max`。显式 `--model MODEL --thinking LEVEL` 可固定整次翻译的配置。参数、恢复与认证细节见 [OpenAI 接口](openai-api.md)。旧 Vertex 脚本供明确的旧 RUN 续作或用户选择使用。
