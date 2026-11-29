# -*- coding: utf-8 -*-
"""
start.py — 音楽BOT + 読み上げBOT + ロール付与BOT の同時起動ランチャー

- このフォルダの .env にトークンを書く（無いBOTは起動しない）:
    MUSIC_DISCORD_TOKEN=音楽BOTのトークン
    DISCORD_TOKEN=読み上げBOTのトークン
- python start.py で全部起動する。
- 片方が落ちたら5秒後に自動で再起動する（常駐用）。
- 止める時は Ctrl+C（両方止まる）。
"""

import os
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent

# ルートの .env を読み込んで子プロセスへ引き継ぐ
try:
    from dotenv import load_dotenv
    load_dotenv(BASE / ".env")
except Exception:
    env_file = BASE / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

BOTS = [
    ("🎵 音楽BOT", BASE / "music" / "music_bot.py", "MUSIC_DISCORD_TOKEN"),
    ("🗣 読み上げBOT", BASE / "tts" / "tts_bot.py", "DISCORD_TOKEN"),
    ("🎭 ロール付与BOT", BASE / "role" / "role_bot.py", "ROLE_DISCORD_TOKEN"),
]


def spawn(name: str, script: Path) -> subprocess.Popen:
    print(f"{name} を起動します: {script}", flush=True)
    return subprocess.Popen(
        [sys.executable, str(script)],
        cwd=str(script.parent),
        env=os.environ.copy(),
    )


def main():
    procs: dict[str, subprocess.Popen] = {}
    for name, script, token_key in BOTS:
        if not os.getenv(token_key):
            print(f"⚠️ {token_key} が未設定なので {name} は起動しません（.env を確認）", flush=True)
            continue
        procs[name] = spawn(name, script)
    if not procs:
        print("❌ 起動できるBOTがありません。.env にトークンを書いてください")
        return
    print("✅ 起動完了。止める時は Ctrl+C", flush=True)
    try:
        while True:
            time.sleep(2)
            for name, script, _ in BOTS:
                p = procs.get(name)
                if p is not None and p.poll() is not None:
                    print(f"⚠️ {name} が終了しました（code={p.returncode}）。5秒後に再起動します", flush=True)
                    time.sleep(5)
                    procs[name] = spawn(name, script)
    except KeyboardInterrupt:
        print("\n🛑 全部のBOTを止めます…", flush=True)
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        for p in procs.values():
            try:
                p.wait(timeout=10)
            except Exception:
                p.kill()
        print("👋 終了しました", flush=True)


if __name__ == "__main__":
    main()
