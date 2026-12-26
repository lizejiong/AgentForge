"""Explicit business repository commands. Only the operator supplies tool locations."""
from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentforge.config.argv import Argv
from agentforge.config.schema import (
    ProjectCommandsConfig,
    TestReportConfig,
    WorktreeBootstrapConfig,
)
from agentforge.config.secrets import reject_secret_literal


class BuildProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tools: dict[str, str] = Field(default_factory=dict)
    install: list[Argv] = Field(default_factory=list, max_length=10)
    build: Argv | None = None
    lint: Argv | None = None
    self_check: Argv | None = None
    test: Argv | None = None
    test_report: TestReportConfig = Field(default_factory=TestReportConfig)

    @model_validator(mode="after")
    def validate_settings(self) -> BuildProfile:
        for argv in [*self.install, self.build, self.lint, self.self_check, self.test]:
            if not argv:
                continue
            line = reject_secret_literal(" ".join(argv), "命令")
            if len(line) > 4096 or re.search(r"(?i)(?:^|[-_. ])(?:token|password|api[_-]?key|secret)[= ]", line):
                raise ValueError("命令过长或包含凭据字段")
            if any("\n" in arg or "\r" in arg for arg in argv):
                raise ValueError("命令参数不能包含换行")
        path = self.test_report.output_path or ""
        if self.test_report.format not in {"raw_output", "auto"}:
            if not path.strip() or not self.test:
                raise ValueError("结构化报告需要测试命令和报告相对路径")
            if (PureWindowsPath(path).drive or PureWindowsPath(path).root or ".." in PureWindowsPath(path).parts
                    or "\\" in path or "\0" in path or any(c in path for c in "?[]:")
                    or "*" in str(PurePosixPath(path).parent) or "**" in path
                    or ("*" in path and (self.test_report.format != "junit" or not path.endswith(".xml")))):
                raise ValueError("报告须为工作区内相对路径，仅 JUnit XML 文件名可包含 *")
        elif path:
            raise ValueError("自动识别或原始输出无需报告路径")
        return self

    def apply(self, project: ProjectCommandsConfig) -> ProjectCommandsConfig:
        return project.model_copy(update={
            "worktree_bootstrap": WorktreeBootstrapConfig(commands=self.install),
            "build": self.build, "lint": self.lint, "self_check": self.self_check, "test": self.test,
            "test_report": self.test_report,
        })


class FrozenBuild(BaseModel):
    commit: str
    tools: dict[str, str]
    versions: dict[str, str]
    project: ProjectCommandsConfig
    manual: bool
