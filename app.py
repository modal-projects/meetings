import asyncio
from contextlib import suppress
from pathlib import Path

import modal

root = Path(__file__).resolve().parent
meeting_s = 4 * 3600
app = modal.App("meetings")
profile = modal.Volume.from_name("meetings-chrome-profile", create_if_missing=True)
archive = modal.Volume.from_name(
    "meetings-archive", create_if_missing=True, environment_name="demos"
)
image = (
    modal.Image.debian_slim(python_version="3.13")
    .apt_install("curl", "fonts-dejavu-core", "xvfb", "x11vnc", "novnc", "websockify")
    .uv_sync(uv_project_dir=str(root), extra_options="--no-dev")
    .run_commands(
        "curl -fsSL https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -o /chrome.deb && apt-get update && apt-get install -y /chrome.deb && rm /chrome.deb",
        "useradd --create-home chrome",
    )
    .add_local_dir(root / "web", "/meetings/web", copy=True)
    .add_local_python_source("app", "bot")
)


@app.server(
    image=image,
    port=8000,
    min_containers=1,
    max_concurrency=4,
    cpu=8,
    memory=8192,
    volumes={"/profile": profile, "/archive": archive},
    secrets=[modal.Secret.from_name("meetings-endpoints")],
    compute_region="us-east",
)
@modal.sessioned()
class Bot:
    @modal.enter()
    async def enter(self):
        import uvicorn

        from bot import Meetings, start_display

        self.display = await start_display()
        self.meetings = Meetings(
            Bot.sessions.terminate.aio,
            archive,
            profile,
            (await Bot.get_url.aio()).rstrip("/"),
        )
        self.http_server = uvicorn.Server(
            uvicorn.Config(
                self.meetings.api, host="0.0.0.0", port=8000, access_log=False
            )
        )
        self.server_task = asyncio.create_task(self.http_server.serve())

    @modal.exit()
    async def exit(self):
        await self.meetings.close()
        self.http_server.should_exit = True
        await self.server_task
        with suppress(ProcessLookupError):
            self.display.terminate()
        await self.display.wait()


@app.function(
    image=image, volumes={"/profile": profile}, timeout=meeting_s, region="us-east"
)
async def login_browser(password: str, events: modal.Queue, stop: modal.Queue):
    import os
    import pwd
    import queue
    import tempfile

    from bot import start_display

    display = await start_display()
    processes = []
    try:
        with tempfile.TemporaryDirectory() as directory:
            auth = str(Path(directory) / "passwd")
            store = await asyncio.create_subprocess_exec(
                "x11vnc",
                "-storepasswd",
                password,
                auth,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if await store.wait():
                raise RuntimeError("could not configure vnc password")
            for command in (
                [
                    "x11vnc",
                    "-display",
                    ":99",
                    "-rfbauth",
                    auth,
                    "-localhost",
                    "-forever",
                    "-shared",
                    "-rfbport",
                    "5900",
                    "-quiet",
                ],
                ["websockify", "--web", "/usr/share/novnc", "8080", "localhost:5900"],
            ):
                processes.append(
                    await asyncio.create_subprocess_exec(
                        *command,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                )
            seed = Path("/profile/seed")
            seed.mkdir(parents=True, exist_ok=True)
            user = pwd.getpwnam("chrome")
            for path in [seed, *seed.rglob("*")]:
                os.chown(path, user.pw_uid, user.pw_gid, follow_symlinks=False)
            browser = await asyncio.create_subprocess_exec(
                "runuser",
                "-u",
                "chrome",
                "--",
                "google-chrome-stable",
                "--user-data-dir=/profile/seed",
                "--profile-directory=Profile 1",
                "--no-first-run",
                "https://accounts.google.com",
                env={**os.environ, "DISPLAY": ":99"},
                stdout=asyncio.subprocess.DEVNULL,
            )
            processes.append(browser)
            try:
                await asyncio.wait_for(browser.wait(), timeout=2)
            except TimeoutError:
                pass
            if browser.returncode is not None:
                raise RuntimeError("chrome failed to start")
            async with modal.forward(8080) as tunnel:
                await events.put.aio(
                    f"{tunnel.url}/vnc.html?autoconnect=1&resize=scale"
                )
                while browser.returncode is None:
                    try:
                        await stop.get.aio(timeout=1)
                        break
                    except queue.Empty:
                        pass
            if browser.returncode is None:
                browser.terminate()
            await browser.wait()
            if browser.returncode not in (0, -15):
                raise RuntimeError("chrome failed to start or exited unexpectedly")
            await profile.commit.aio()
    finally:
        for process in processes + [display]:
            if process.returncode is None:
                process.terminate()
            await process.wait()


@app.function(
    image=image,
    volumes={"/profile": profile},
    schedule=modal.Cron("0 12 * * *"),
    timeout=600,
    region="us-east",
)
async def keepalive():
    import os
    import re
    import shutil
    import tempfile

    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    from playwright.async_api import async_playwright

    from bot import browser_args, copy_profile, profile_ignore, start_display

    display = await start_display()
    try:
        with tempfile.TemporaryDirectory() as directory:
            await copy_profile(directory)
            async with async_playwright() as playwright:
                context = await playwright.chromium.launch_persistent_context(
                    directory,
                    channel="chrome",
                    ignore_default_args=["--enable-automation"],
                    headless=False,
                    no_viewport=True,
                    args=browser_args,
                    env={**os.environ, "DISPLAY": ":99"},
                )
                page = await context.new_page()
                await page.goto(
                    "https://meet.google.com/", wait_until="domcontentloaded"
                )
                try:
                    await page.get_by_role(
                        "button", name=re.compile(r"^Google Account:")
                    ).wait_for(timeout=60000)
                except PlaywrightTimeoutError:
                    raise RuntimeError(
                        "google session expired; re-run modal run app.py::login"
                    ) from None
                finally:
                    await context.close()
            shutil.copytree(
                directory, "/profile/seed", dirs_exist_ok=True, ignore=profile_ignore
            )
            await profile.commit.aio()
    finally:
        display.terminate()
        await display.wait()


@app.local_entrypoint()
def login():
    import secrets

    password = secrets.token_urlsafe(6)
    with modal.Queue.ephemeral() as events, modal.Queue.ephemeral() as stop:
        call = login_browser.spawn(password, events, stop)
        print(f"novnc: {events.get(timeout=180)}", flush=True)
        print(f"password: {password}", flush=True)
        try:
            input("press enter after signing in to save the profile: ")
        finally:
            stop.put(True)
            call.get()
            print("profile saved", flush=True)
