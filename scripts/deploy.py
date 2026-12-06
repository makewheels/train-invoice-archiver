#!/usr/bin/env python3
"""部署 train-invoice-archiver 到腾讯云云函数（SCF，ap-beijing）。

架构：计算在腾讯云 SCF，存储仍在阿里云（OSS 存文件、Tablestore 存元数据）。
因此函数环境变量里带一组阿里云 RAM 用户（train-invoice-archiver-runtime）的 AK。

前置：
  - tccli 已配置（ap-beijing）
  - 应用密钥通过环境变量或 Infisical tools/prod /train-invoice-archiver 提供
  - uv 用于安装代码包依赖
  - COS 桶 train-invoice-archiver-code-1253319037 用于代码包中转

用法：python3 scripts/deploy.py
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_pkg import build  # noqa: E402

REGION = "ap-beijing"
FUNCTION = "train-invoice-archiver"
NAMESPACE = "default"
COS_BUCKET = "train-invoice-archiver-code-1253319037"
COS_KEY = "train-invoice-archiver/code.zip"
INFISICAL_PROJECT = "79c61872-d992-44c7-a5ae-d3e70e004e7f"
SECRET_KEYS = [
    "EMAIL_ACCOUNT", "EMAIL_AUTH_CODE", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_CHAT_ID",
    "ALIBABA_CLOUD_ACCESS_KEY_ID", "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
]
DESCRIPTION = "12306 invoice archiver: QQ mail -> parse -> Aliyun OSS + Tablestore -> Feishu"
FUNCTION_ARGS = ("--region", REGION, "--FunctionName", FUNCTION, "--Namespace", NAMESPACE)


def tccli(*args: str) -> subprocess.CompletedProcess:
    """调用 tccli；装在本机 python 里就用模块方式，否则退回可执行文件。"""
    if importlib.util.find_spec("tccli"):
        cmd = [sys.executable, "-c", "from tccli.main import main; raise SystemExit(main())", *args]
    else:
        cmd = [shutil.which("tccli") or "tccli", *args]
    return subprocess.run(cmd, capture_output=True, text=True)


def secrets() -> dict[str, str]:
    env = {key: os.environ.get(key, "") for key in SECRET_KEYS}
    missing = [key for key, value in env.items() if not value]
    if not missing:
        return env
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise SystemExit("缺少 GitHub 应用密钥：" + "、".join(missing))

    try:
        out = subprocess.run(
            ["infisical", "secrets-manager", "secrets", "get",
             "--projectId", INFISICAL_PROJECT, "--env", "prod", "--path", "/train-invoice-archiver",
             "--output", "json", "--domain=https://secrets.a4.fit"],
            check=True, capture_output=True, text=True,
        )
        data = {s["secretKey"]: s["secretValue"] for s in json.loads(out.stdout)}
    except (OSError, subprocess.CalledProcessError, ValueError, TypeError, KeyError):
        raise SystemExit("无法从 Infisical 读取应用密钥，请检查 CLI 和登录状态，或设置以下环境变量："
                         + "、".join(missing)) from None
    missing = [key for key in SECRET_KEYS if not data.get(key)]
    if missing:
        raise SystemExit("Infisical 缺少应用密钥：" + "、".join(missing))
    return {k: data[k] for k in SECRET_KEYS}


def main() -> int:
    argparse.ArgumentParser(description="部署到腾讯云 SCF（ap-beijing）。").parse_args()
    app_secrets = secrets()
    with tempfile.TemporaryDirectory(prefix="train-invoice-deploy-") as directory:
        return deploy(app_secrets, Path(directory))


def deploy(app_secrets: dict[str, str], directory: Path) -> int:
    zip_path = build(directory / "build")

    upload = tccli("cos", "upload", "--bucket", COS_BUCKET,
                   "--local_path", str(zip_path), "--cos_key", COS_KEY, "--region", REGION,
                   "--log_file", str(directory / "cos-upload.log"))
    # COS 插件有时只打印 Error，并以 0 退出。
    if upload.returncode != 0 or any(line.startswith("Error:") for line in upload.stdout.splitlines()):
        print("上传代码包失败:", upload.stdout, upload.stderr)
        return 1

    env = {"Variables": [{"Key": k, "Value": v} for k, v in app_secrets.items()]}
    common = {
        "FunctionName": FUNCTION, "Namespace": NAMESPACE,
        "MemorySize": 512, "Timeout": 600,
        "Environment": env,
        # 不创建 COS/CLS 日志：SCF 建函数默认会开通 CLS 并产生费用
        "ClsLogsetId": "", "ClsTopicId": "",
    }

    current = _get_function()
    if current.returncode == 0:
        # 先更新配置（环境变量/超时/内存），再更新代码
        _wait_until_active(current)
        r = tccli("scf", "UpdateFunctionConfiguration", "--region", REGION,
                  "--cli-input-json", _write_params(directory / "scf-cfg.json", common))
        if r.returncode != 0:
            print("更新配置失败:", (r.stdout or r.stderr)[:300])
            return 1
        before = _wait_until_active()["ModTime"]
        code = {
            "FunctionName": FUNCTION, "Namespace": NAMESPACE,
            "Handler": "index.handler",
            "ZipFile": base64.b64encode(zip_path.read_bytes()).decode(),
        }
        r = tccli("scf", "UpdateFunctionCode", "--region", REGION,
                  "--cli-input-json", _write_params(directory / "scf-code.json", code))
        if r.returncode != 0:
            print("更新代码失败:", (r.stdout or r.stderr)[:300])
            return 1
        if _wait_until_active()["ModTime"] == before:
            print("警告：代码可能未更新（ModTime 未变），建议复查 GetFunction")
    elif any(error in current.stdout + current.stderr
             for error in ("ResourceNotFound.Function", "InvalidParameterValue.FunctionName")):
        params = dict(common, Description=DESCRIPTION, Handler="index.handler", Runtime="Python3.10",
                      AutoCreateClsTopic="FALSE",
                      Code={"CosBucketName": COS_BUCKET, "CosObjectName": "/" + COS_KEY,
                            "CosBucketRegion": REGION})
        create = tccli("scf", "CreateFunction", "--region", REGION,
                       "--cli-input-json", _write_params(directory / "scf-create.json", params))
        if create.returncode != 0:
            print("创建失败:", (create.stdout or create.stderr)[:300])
            return 1
        _wait_until_active()
    else:
        print("查询函数失败:", (current.stdout or current.stderr)[:300])
        return 1

    trigger = tccli("scf", "CreateTrigger", *FUNCTION_ARGS,
                    "--TriggerName", "daily", "--Type", "timer",
                    "--TriggerDesc", "0 0 20 * * * *", "--Enable", "OPEN")
    if trigger.returncode != 0 and "已存在" not in (trigger.stdout + trigger.stderr):
        print("触发器:", (trigger.stdout or trigger.stderr)[:200])

    print("deployed", FUNCTION, "->", "Tencent SCF", REGION)
    return 0


def _get_function() -> subprocess.CompletedProcess:
    return tccli("scf", "GetFunction", *FUNCTION_ARGS, "--ShowCode", "FALSE",
                 "--output", "json", "--filter", "{Status: Status, ModTime: ModTime}")


def _wait_until_active(current: subprocess.CompletedProcess | None = None) -> dict:
    deadline = time.monotonic() + 120
    if current is None:
        time.sleep(2)
        current = _get_function()
    while True:
        if current.returncode != 0:
            raise SystemExit("查询函数状态失败：" + (current.stdout or current.stderr)[:300])
        info = json.loads(current.stdout)
        status = info["Status"]
        if status == "Active":
            return info
        if status not in {"Creating", "Updating", "Publishing"}:
            raise SystemExit(f"函数状态异常：{status}")
        if time.monotonic() >= deadline:
            raise SystemExit(f"等待函数恢复可用超时，当前状态：{status}")
        time.sleep(3)
        current = _get_function()


def _write_params(path: Path, params: dict) -> str:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(params, output, ensure_ascii=False)
    return "file://" + str(path)


if __name__ == "__main__":
    raise SystemExit(main())
