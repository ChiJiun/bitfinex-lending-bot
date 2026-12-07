# 这个目录是什么？

这里是 GitHub Pages 的**发布输出目录**，不是项目说明文档。公开看板从本目录发布（仓库 Settings → Pages：分支 `master`，目录 `/docs`）。

- **前端源码在 `src/web/`。** 请改那里，不要直接编辑本目录里的 `index.html`、`css/`、`js/`。发布脚本会把 `src/web/` 复制过来，你在这里的修改会被覆盖。
- **`data.json` 由机器人写入**（`python -m lending.publish`），内容是账户状态、配置和运行日志。发布时不会用源码覆盖较新的 `data.json`。
- **请不要删除或重命名本目录。** GitHub 的「从分支部署」只允许源目录为仓库根 `/` 或 `/docs`。改名或删掉会导致公开看板 404。

项目说明请看仓库根目录的 [README.md](../README.md)。
