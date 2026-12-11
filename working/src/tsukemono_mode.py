"""Tsukemono Edition（TTSなし・音響特化）モード判定の共有ヘルパー。

main.py は import 前判定のため .env ファイルも読むが、UI 側は起動時に
環境変数が渡る前提（start スクリプトで export）で実行時判定する。
"""
import os

_KEYS = ("YOMIAGE_TSUKEMONO", "TSUKEMONO_EDITION")
_TRUE = ("1", "true", "yes", "on")


def tsukemono_mode() -> bool:
    return any(
        os.environ.get(key, "").strip().lower() in _TRUE for key in _KEYS
    )
