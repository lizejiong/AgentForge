"""Non-mutating project preflight. No repository script is executed here."""
import os
import shutil

from agentforge.config.build_profile import BuildProfile
from agentforge.config.toolchains import resolve_tools
from agentforge.kernel import process
from agentforge.requirements._vcs import capability_for
from agentforge.requirements.models import Repository


def delivery_check(remote: str | None) -> str:
    if not remote:
        return "本地仓库 · 交付时核对 origin 与目标分支"
    if not capability_for(remote)["create_pr"]:
        return "仅支持 Git 同步，需在对应平台手动交付"
    if not shutil.which("gh"):
        return "GitHub PR 不可用，需管理员安装 gh"
    return "支持 GitHub PR · 登录状态和远端写权限待交付时验证"


def check_profile(repo: Repository, profile: BuildProfile) -> dict:
    test = profile.test or []
    if (profile.test_report.format == "auto" and test and os.path.basename(test[0]).lower() in {"npm", "pnpm", "yarn"}
            and (test[1:2] == ["test"] or test[1:3] == ["run", "test"])):
        raise ValueError("无法自动收集项目 test 脚本的报告。请选择 Vitest、Jest，或填写脚本输出的报告格式和路径。")
    env = os.environ.copy()
    versions = resolve_tools(profile.tools, env=env)
    checks = []
    for command in [*profile.install, profile.build, profile.lint, profile.self_check, profile.test]:
        if command:
            try:
                if repo.source_mode == "managed" and os.path.dirname(command[0]):
                    checks.append(f"{command[0]} · 仓库脚本将在实际工作树核验")
                    continue
                process.resolve_argv(command, env=env, cwd=repo.path)
                checks.append(f"{command[0]} · 找到入口")
            except (OSError, ValueError):
                checks.append(f"{command[0]} · 当前未找到入口，请核对工具或安装步骤")
    if not profile.test:
        checks.append("未配置测试命令，无法生成自动测试证据")
    elif profile.test_report.format == "raw_output":
        checks.append("仅日志模式用于诊断，无法通过自动验收")
    return {"checks": checks, "versions": versions}
