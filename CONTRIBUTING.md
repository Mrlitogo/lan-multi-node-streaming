# 参与贡献 / Contributing

感谢你愿意参与这个项目。

## 反馈问题

- 提 Issue 前先搜一下是否已有相同问题；
- 使用 Bug 模板填写，附上系统版本、日志（注意脱敏：不要贴 IP、密码、密钥、机器人地址）。

## 提交代码

1. Fork 本仓库；
2. 新建分支：`git checkout -b fix/your-change`；
3. 修改后本地自检：
   - Python：`python3 -m py_compile` 或 `python3 -c "import ast; ast.parse(open('文件').read())"`；
   - Shell：`bash -n 脚本.sh`；
   - 不要提交密钥、真实 IP、日志、录像文件；
4. 提交 PR，说明"改了什么、为什么、怎么验证"。

## 文档

文档同样欢迎补充：

- `docs/使用手册.md`：面向新手的使用说明；
- `docs/ARCHITECTURE.md`：架构与工作原理；
- `docs/主机部署手册.md`、`docs/从机部署手册.md`：部署与排障。

## 约定

- 代码与文档保持"无真实环境信息"（IP 用 `192.168.1.x` 之类的示例）；
- 提交信息用一句话说明改动，例如 `Update console acknowledgment text`；
- 大改动请先开 Issue 讨论，避免白做。
