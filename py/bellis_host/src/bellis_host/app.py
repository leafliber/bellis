"""Windows live process launcher and host CLI."""

import argparse
import asyncio
import os
import signal
import subprocess
import sys
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from bellis_common.agent_events import DEFAULT_GAME_LINK_TARGET
from bellis_common.cred import (
    DEFAULT_SESSION_TARGET,
    CredError,
    delete_session_info,
    read_session_info,
)
from bellis_common.launcher import python_command, wait_or_kill

from . import watchdog
from .game_link import GameLinkConfig
from .game_permit import GamePermitConfig
from .host_runtime import HostApp as HostApp
from .host_runtime import HostConfig as HostConfig
from .host_runtime import StartInfo as StartInfo
from .obs import resolve_obs_password


async def _serve(cfg: HostConfig) -> int:
    app = HostApp(cfg)
    try:
        info = await app.start()
        managed = os.getenv("BELLIS_LAUNCHER_STDIN") == "1"
        if not managed:
            print(f"Host PID: {os.getpid()}", flush=True)
        print(f"Stage URL: {info.stage_url}", flush=True)
        print(f"Console Login URL: {info.console_login_url}", flush=True)
        if managed:
            await asyncio.to_thread(sys.stdin.buffer.read, 1)
        else:
            await asyncio.Event().wait()
    finally:
        await app.close()
    return 0


def _cleanup_host_cred(target: str | None, host_pid: int) -> None:
    with suppress(CredError):
        if target and (info := read_session_info(target)) and info.launcher_pid == host_pid:
            delete_session_info(target)


def _live(cfg: HostConfig, args: argparse.Namespace) -> int:
    cred = watchdog.new_credentials()
    channel_env = dict(BELLIS_CHANNEL_PATH=cred.path, BELLIS_CHANNEL_KEY=cred.encoded_key)
    obs = cfg.obs
    command = [
        str(watchdog.find_watchdog_executable()),
        "--obs-url",
        obs.url,
        "--stage-source",
        obs.stage_source,
        "--safe-scene",
        obs.safe_scene,
        "--heartbeat-timeout-ms",
        str(cfg.watchdog_timeout_ms),
        "--exit-on-stop",
        "--once",
    ]
    if obs.stop_stream:
        command.append("--stop-stream")
    options = [
        f"--db={cfg.db_path}",
        f"--console-port={cfg.console.port}",
        f"--stage-port={cfg.stage.port}",
    ]
    target = cfg.permit.cred_target
    options.append(f"--permit-cred={target}" if target else "--no-permit-cred")
    link_target = cfg.game_link.cred_target
    options.append(f"--link-cred={link_target}" if link_target else "--no-link-cred")
    for flag, path in (
        ("llm-config", cfg.llm_config_path),
        ("tts-config", cfg.tts_config_path),
        ("config", args.config),
        ("telemetry", cfg.telemetry_path),
    ):
        if path:
            options.append(f"--{flag}={path}")
    if not cfg.enable_obs:
        options.append("--no-obs")
    if cfg.reset_knowledge_on_start:
        options.append("--reset-all")
    elif cfg.reset_memory_on_start:
        options.append("--reset-memory")
    group = subprocess.CREATE_NEW_PROCESS_GROUP
    wd_env = {**os.environ, **channel_env, watchdog.ENV_OBS_PASSWORD: resolve_obs_password(obs)}
    wd = subprocess.Popen(command, env=wd_env, creationflags=group)
    try:
        host_cmd, executable, host_env = python_command("bellis_host.app", ["serve", *options])
        host = subprocess.Popen(
            host_cmd,
            executable=executable,
            stdin=subprocess.PIPE,
            env={**host_env, **channel_env, "BELLIS_LAUNCHER_STDIN": "1"},
            creationflags=group,
        )
        try:
            print(f"Watchdog PID: {wd.pid}\nHost PID: {host.pid}", flush=True)
            while wd.poll() is None:
                with suppress(subprocess.TimeoutExpired):
                    return host.wait(0.2)
        finally:
            assert host.stdin
            host.stdin.close()
            status = wait_or_kill(host, 10)
            _cleanup_host_cred(target, host.pid)
            _cleanup_host_cred(link_target, host.pid)
        return status or wd.returncode
    finally:
        wait_or_kill(wd, 15)  # Allow the Rust peer to finish its OBS batch after Host loss.


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bellis-host")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "live"):
        sub = commands.add_parser(name)
        for flag in ("--config", "--llm-config", "--tts-config", "--db", "--telemetry"):
            sub.add_argument(flag, type=Path)
        sub.add_argument("--permit-cred")
        sub.add_argument("--no-permit-cred", action="store_true")
        sub.add_argument("--link-cred")
        sub.add_argument("--no-link-cred", action="store_true")
        sub.add_argument("--no-obs", action="store_true")
        sub.add_argument("--reset-memory", action="store_true")
        sub.add_argument("--reset-all", action="store_true")
        sub.add_argument("--console-port", type=int)
        sub.add_argument("--stage-port", type=int)
        if name == "serve":
            sub.add_argument("--no-watchdog", action="store_true")
        else:
            sub.add_argument("--watchdog-timeout-ms", type=int)
    args = parser.parse_args(argv)
    try:
        cfg = (
            HostConfig.from_toml(
                args.config,
                default_permit_cred=DEFAULT_SESSION_TARGET,
                default_link_cred=DEFAULT_GAME_LINK_TARGET,
            )
            if args.config
            else HostConfig(
                permit=GamePermitConfig(cred_target=DEFAULT_SESSION_TARGET),
                game_link=GameLinkConfig(cred_target=DEFAULT_GAME_LINK_TARGET),
            )
        )
        if args.no_permit_cred or args.permit_cred is not None:
            target = None if args.no_permit_cred else args.permit_cred or None
            cfg = replace(cfg, permit=replace(cfg.permit, cred_target=target))
        if args.no_link_cred or args.link_cred is not None:
            target = None if args.no_link_cred else args.link_cred or None
            cfg = replace(cfg, game_link=replace(cfg.game_link, cred_target=target))
        cfg = replace(
            cfg,
            db_path=args.db or cfg.db_path,
            enable_obs=cfg.enable_obs and not args.no_obs,
            telemetry_path=args.telemetry or cfg.telemetry_path,
            llm_config_path=args.llm_config or cfg.llm_config_path,
            tts_config_path=args.tts_config or cfg.tts_config_path,
            reset_memory_on_start=cfg.reset_memory_on_start or args.reset_memory or args.reset_all,
            reset_knowledge_on_start=cfg.reset_knowledge_on_start or args.reset_all,
        )
        if args.console_port is not None:
            cfg = replace(cfg, console=replace(cfg.console, port=args.console_port))
        if args.stage_port is not None:
            cfg = replace(cfg, stage=replace(cfg.stage, port=args.stage_port))
        if args.command == "serve":
            enabled = cfg.enable_watchdog or os.getenv("BELLIS_LAUNCHER_STDIN") == "1"
            cfg = replace(cfg, enable_watchdog=enabled and not args.no_watchdog)
            return asyncio.run(_serve(cfg))
        if args.watchdog_timeout_ms is not None:
            cfg = replace(cfg, watchdog_timeout_ms=args.watchdog_timeout_ms)
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
        return _live(cfg, args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
