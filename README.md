# mdimg-janitor

[![CI](https://github.com/Fcp888/mdimg-janitor/actions/workflows/ci.yml/badge.svg)](https://github.com/Fcp888/mdimg-janitor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

**Find broken image links, quarantine unused screenshots and shrink Markdown vaults locally.**  
**在本地检查 Typora 和 Obsidian 图片断链，隔离闲置截图，按需转换 WebP，支持按批次回滚。**

[English](#english) · [中文](#中文) · [CLI](#cli) · [Development / 开发](#development--开发)

![Offline HTML vault audit report](docs/report.png)

## English

One command audits a folder of Markdown notes. It follows local paths, including Chinese filenames, spaces, percent escapes, Typora `.assets` directories and Obsidian embeds. No network requests or editor plugins. Python 3.10+ and the standard library cover everything except WebP encoding.

### Install from this checkout

```sh
python -m pip install .
# Optional, for compression
python -m pip install ".[compress]"
```

Use `python -m mdimg_janitor` if the console script directory is outside your PATH. For a source-only run, set `PYTHONPATH=src` in your shell first. No PyPI release is required.

### CLI

Replace `./vault` with the **whole vault**, including all notes that share images. Close editors and pause sync before applying changes. Start with a backup.

```sh
mdimg-janitor scan ./vault
mdimg-janitor scan ./vault --min-kb 150 --json --report audit.html
mdimg-janitor scan ./vault --ignore "exports/**" --ignore "*.generated.md"

mdimg-janitor fix-links ./vault
mdimg-janitor fix-links ./vault --apply

mdimg-janitor quarantine ./vault --dry-run
mdimg-janitor quarantine ./vault --apply

mdimg-janitor compress ./vault --min-kb 150 --format webp --quality 82 --resize 1600
mdimg-janitor compress ./vault --min-kb 150 --to webp --quality 82 --resize 1600 --apply

# Substitute the exact manifest path printed by an applied command
mdimg-janitor rollback "./vault/.mdimg_backup/<run>/manifest.json"
```

By default, `scan` flags images **over 1 MiB** and `compress` uses the same cutoff. To include screenshots **at least 150 KiB**, pass `--min-kb 150` or `--min-bytes 153600` to either command. Use one non-negative integer. Smaller images still count in the rest of the audit.

| Command | What to expect |
| --- | --- |
| `scan` | Counts notes, image files and remote occurrences. Lists unresolved links with line numbers, orphan paths, SHA-256 groups, redundant bytes and oversized images. `--json` prints structured data. `--report` creates a new standalone HTML file. |
| `fix-links` | Tries a unique filename, then a unique stem across extensions. Review candidates before applying. A matching name cannot prove identity. |
| `quarantine` | Moves orphans under `.mdimg_quarantine/<run>/files/` with the vault layout intact. All potential repair targets, including ambiguous ones, are protected. |
| `compress` | Tries every PNG/JPEG that meets the size threshold, including orphans. Keeps only strictly smaller WebPs. Skips collisions and unresolved candidates. Rechecks link resolution before committing the batch. |
| `rollback` | Immediately restores one run. Use the original manifest in place. Undo overlapping runs newest first. |

All three maintenance commands preview by default. **Only `--apply` writes changes.** A preview of compression actually encodes images to measure savings. Quality ranges from 0 to 100. Pillow with WebP support is preferred. A trusted `cwebp` on an absolute PATH entry is the fallback. `--resize` takes a pixel width and preserves aspect ratio. Pillow only downsizes, while `cwebp` can upscale to the requested width. Re-encoding is lossy and may discard metadata. Review orientation, color and animation before removing any backups. Savings exclude archives and temporary space.

### What counts as a reference?

```markdown
![Typora](<./笔记.assets/图 1(原).png> "caption")
![Encoded](./assets/%E5%9B%BE%201.png)
![Reference][cover]
[cover]: ../images/cover.jpg
<img alt="Diagram" src="images/diagram.png">
![[图 1.png|300]]
![[images/diagram.png#anchor]]
```

- Scans `.md`, `.markdown` and `.mdown` in UTF-8 (optional BOM) or BOM-marked UTF-16. Edits replace destination spans only, preserving line endings, titles, query strings, fragments and wiki options. A decoding error stops the operation.
- Markdown and HTML paths are relative to the note. A leading slash starts at the vault root. Wiki paths may use a unique suffix or basename. Explicit `./` and `../` are note-relative. Matching follows host case rules on Windows and Linux. Paths escaping the root are flagged and never repaired. URLs and data URIs are skipped. Ordinary links to image files and image definitions also protect assets.
- Ignores backtick and tilde fences, inline code spans and HTML comments. Also protects image references inside Obsidian `.canvas` JSON file nodes and common YAML frontmatter fields (`cover`, `image`, `images`, `banner`, `thumbnail`, `social_image`, `og_image`, `featured_image`, `hero`, `header_image`, `attachments`) — those assets are shielded from `quarantine` and skipped during `compress`, and malformed `.canvas` files block `quarantine` conservatively. CSS, plugin-generated embeds, `srcset`, indented code and custom Typora root settings remain out of scope. An orphan is only unreferenced **within the scanned scope**.
- Skips symlinks, junctions, `.git`, `node_modules`, `.obsidian`, `.trash`, `.mdimg_quarantine` and `.mdimg_backup`. Repeat `--ignore` on each command. Globs use case-sensitive Python `fnmatch` against basenames and vault-relative paths with forward slashes. Ignored notes cannot protect images or receive rewritten links.
- Exit codes are 0 for a completed audit or operation (including findings and skips), 1 for operational errors and 2 for invalid command syntax. Reports include private paths. Review them before sharing.

### Recovery model

Applied runs save originals and a JSON manifest under `.mdimg_backup/<run>/` or `.mdimg_quarantine/<run>/`. Keep the vault and its archives together at the original location. The manifest records SHA-256 values before and after each change. Rollback checks the entire batch and rejects modified notes, changed WebPs, damaged backups and conflicting destinations. Use only your own trusted manifests. Hashes detect content changes but cannot authenticate a manifest.

Writes are atomic **per file** on a local filesystem supporting hard links and atomic replacement. A failure attempts automatic recovery. If interrupted, verify that no other writer is active, clear a stale `.mdimg.lock` if present, and run `rollback` against the prepared manifest. Recovery can resume from partially restored files. Archives remain after undo. Keep independent backups. External edits, power loss, unusual filesystems and hostile concurrent writers are outside the transaction guarantee.

## 中文

### 安装和使用

在项目目录执行 `python -m pip install .`。如需压缩，执行 `python -m pip install ".[compress]"`，也可以使用 PATH 中已有的 `cwebp`。支持 Python 3.10 及以上。扫描、修复、隔离和回滚只用标准库，无需上传笔记。

以 PowerShell 为例，先备份整个笔记库，关闭编辑器并暂停同步。把路径换成包含全部共享图片和笔记的目录。

```powershell
$vault = "D:\笔记库"
mdimg-janitor scan $vault --min-kb 150 --report "图片体检.html"
mdimg-janitor scan $vault --json --ignore "导出/**"
mdimg-janitor fix-links $vault
mdimg-janitor quarantine $vault
mdimg-janitor compress $vault --min-kb 150 --to webp --quality 82 --resize 1600
```

后三条命令默认预演，确认结果后在对应命令末尾加 `--apply`。建议先修复，再重新扫描，最后隔离或压缩。每次操作都要重复传入相同的 `--ignore` 参数。HTML 报告可离线打开，只能写入新文件。报告包含本地路径，分享前请检查。

`scan` 默认把大于 1 MiB 的图片列为大图，`compress` 默认使用相同门槛。两个命令都可加 `--min-kb 150` 或 `--min-bytes 153600`，选中 **150 KiB 及以上**的图片。两个参数只能选一个，值为非负整数。较小的图片仍参与其他扫描统计。

| 功能 | 判断规则 |
| --- | --- |
| 体检 | 统计笔记、本地图片、远程引用次数、断链、孤图、重复组和大图。重复按 SHA-256 判断，冗余字节按每组保留一份计算。 |
| 修复 | 优先找唯一同名文件，再找唯一同主文件名的图片。候选有多个时列出并跳过。文件名无法证明原图身份，执行前请核对。 |
| 隔离 | 保留所有断链候选。其余未引用图片按原目录结构存入 `.mdimg_quarantine/<批次>/files/`。 |
| 压缩 | 处理达到大小门槛的 PNG/JPEG，包括孤图。仅保留严格变小的 WebP。跳过同名冲突与待修复候选。原图和改写前的笔记存入 `.mdimg_backup/<批次>/files/`。 |
| 回滚 | 使用原位置的清单执行 `mdimg-janitor rollback "清单完整路径"`，立即恢复一个批次。多个批次有重叠时从最新的开始。 |

**扫描范围决定孤图判断。** 支持 UTF-8（可带 BOM）和带 BOM 的 UTF-16，保留换行、标题、锚点、URL 编码风格和 Wiki 尺寸参数。Markdown、HTML 默认相对笔记，前导斜杠表示库根，Wiki 支持唯一文件名或路径后缀。越界链接不修复。围栏代码、行内代码、HTML 注释和远程图片不计入本地引用。

默认跳过符号链接、目录联接、`.git`、`node_modules`、`.obsidian`、`.trash` 和两个归档目录。忽略规则匹配区分大小写的文件名或以正斜杠分隔的相对路径。v0.3.0 起同时扫描 Obsidian `.canvas` JSON 的文件节点与常见 YAML frontmatter 图片字段（`cover`/`image`/`images`/`banner`/`thumbnail` 等）：匹配的图片会被保护不被隔离、压缩时也跳过不改写，若存在无法解析的 `.canvas` 会保守阻止隔离。插件动态引用、CSS、自定义图片根目录及复杂嵌套语法仍可能漏检，隔离前请检查列表。

压缩质量范围为 0–100，预演也会实际编码以计算收益。Pillow 优先，只缩小图片。备用的 `cwebp` 按指定宽度等比缩放，可能放大。重新编码有损，可能影响元数据、方向、颜色或动画。归档和临时文件需要额外空间。

**回滚前会整批核对 SHA-256。** 笔记已修改、备份损坏、目标被占用或新图片已变化时停止。只使用自己生成并信任的清单。文件系统需支持硬链接和原子替换。每个文件独立原子写入，多文件操作中断后可凭清单恢复。如遇残留的 `.mdimg.lock`，先确认无其他写入进程，再移除锁并回滚。保留原库路径与归档，回滚完成后归档仍在。

## Development / 开发

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python -m pip install -e ".[compress]" pytest
python -m pytest -q
```

CI covers Windows and Linux on Python 3.10–3.14, first without optional dependencies and then with Pillow. Tests use synthetic temporary vaults.

[MIT License](LICENSE) © Fcp888
