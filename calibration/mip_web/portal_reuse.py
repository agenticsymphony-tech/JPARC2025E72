"""Keep the SSH tunnel open when a compatible calibration portal already exists."""
import argparse
import json
import time
import urllib.error
import urllib.request


def compatible(health):
    return (isinstance(health, dict) and health.get("service") == "e72_calib_portal"
            and type(health.get("version")) is int and health["version"] == 1
            and isinstance(health.get("features"), list)
            and "detector_review" in health["features"])


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=int, nargs="?")
    parser.add_argument("--kaon", action="store_true")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args(argv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/portal-health", timeout=2) as response:
            health = json.load(response)
    except urllib.error.HTTPError:
        print(f"ポート{args.port}には別のWebが応答しています。元の起動端末で停止するか、別のCALIB_PORTを指定してください。", flush=True)
        return 2
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            return 1  # Nothing is listening: mip_remote.sh may start a new portal.
        print(f"ポート{args.port}のWebへ接続できません。接続と既存の起動端末を確認してください。", flush=True)
        return 2
    except (OSError, ValueError):
        print(f"ポート{args.port}のWebから正常な応答を取得できません。既存の起動端末を確認してください。", flush=True)
        return 2
    if not compatible(health):
        print(f"ポート{args.port}のWebは検出器選択に対応していません。元の起動端末で停止して起動し直すか、別のCALIB_PORTを指定してください。", flush=True)
        return 2
    query = f"?run={args.run}" if args.run is not None else ""
    if args.kaon:
        query += ("&" if query else "?") + "particle=K"
    print(f"open http://localhost:{args.port}/{query}  (existing calibration portal; Ctrl-C closes connection)", flush=True)
    try:
        while True:
            time.sleep(30)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
