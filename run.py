import sys
import os
import argparse
import contextlib
import fcntl
import uvicorn
from dotenv import load_dotenv

load_dotenv()

from app import database as database_module
from app.database import init_db
from app.scraper import MadouScraper


@contextlib.contextmanager
def _exclusive_worker_lock():
    """Share the same exclusive queue/DB lock as the Web lifespan."""
    lock_dir = os.path.dirname(os.path.abspath(database_module.DB_PATH))
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, ".cnmuse-worker.lock")
    with open(lock_path, "a+b") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "CNMuse Web 服务或另一实例正在运行并占用任务锁；请先停止常驻服务或改用 Web 工作台触发任务"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def main():
    parser = argparse.ArgumentParser(description="CNMuse 影视资产调度中心")
    parser.add_argument("command", nargs="?", default="web", help="运行命令: web, update-actors, sync-actor, sync-subscribed")
    parser.add_argument("--actor", type=str, help="指定演员名称 (配合 sync-actor)")
    parser.add_argument("--pages", type=int, default=None, help="单次覆盖每位艺人的最大翻页数 (1-50)；默认读取系统设置")
    parser.add_argument("--no-push", action="store_true", help="不推送 CD2 下载")
    parser.add_argument("--port", type=int, default=8000, help="Web 端口")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Web 监听地址（远程访问需配置 CNMUSE_USERNAME/PASSWORD）")

    args = parser.parse_args()

    if args.pages is not None and not 1 <= args.pages <= 50:
        parser.error("--pages 必须在 1 到 50 之间")

    if args.command == "web":
        print(f">>> 正在启动 Web 服务: http://{args.host}:{args.port}")
        uvicorn.run("app.api:app", host=args.host, port=args.port, reload=False, access_log=False)
        return

    if args.command not in {"update-actors", "sync-actor", "sync-subscribed"}:
        parser.print_help()
        return

    if args.command == "sync-actor" and not args.actor:
        print("错误: 请通过 --actor 参数指定演员名称, 例如: python run.py sync-actor --actor 梓怡学妹")
        sys.exit(1)

    try:
        with _exclusive_worker_lock():
            init_db()
            if args.command == "update-actors":
                print(">>> 正在同步全部演员列表...")
                scraper = MadouScraper()
                res = scraper.fetch_all_actors()
                print(f">>> 同步完成: 共 {res.get('total')} 位, 新增 {res.get('new')} 位, 更新 {res.get('updated')} 位")
                sys.exit(0)
            elif args.command == "sync-actor":
                print(f">>> 正在同步演员 [{args.actor}] 的作品...")
                scraper = MadouScraper()
                res = scraper.fetch_actor_videos(args.actor, max_pages=args.pages, auto_push=not args.no_push)
                print(f">>> 抓取完成: 扫描到 {res.get('total_found')} 部, 新增/更新 {res.get('new_count')} 部, 推送下载 {res.get('pushed_count')} 部")
                sys.exit(0)
            elif args.command == "sync-subscribed":
                print(">>> 正在检查并同步所有已订阅演员作品...")
                scraper = MadouScraper()
                res = scraper.sync_all_subscribed_actors(max_pages=args.pages)
                print(f">>> 订阅同步完成: 共检查 {res.get('synced_actors')} 位演员, 推送下载 {res.get('total_pushed')} 部")
                sys.exit(0)
    except RuntimeError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
