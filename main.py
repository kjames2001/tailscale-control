import asyncio
import decky_plugin
import os
import pwd
import re
import logging

os.environ["XDG_RUNTIME_DIR"] = "/run/user/{}".format(os.getuid())
# Setup environment variables
deckyHomeDir = decky_plugin.DECKY_HOME
settingsDir = decky_plugin.DECKY_PLUGIN_SETTINGS_DIR
loggingDir = decky_plugin.DECKY_PLUGIN_LOG_DIR
logger = decky_plugin.logger

# Add install directories used by https://github.com/tailscale-dev/deck-tailscale
# and Nix (https://github.com/saumya-banthia/tailscale-control/issues/7) to the PATH.
# The Nix profile lives in the Decky user's home, which is not /home/deck on Bazzite.
userHome = getattr(decky_plugin, "DECKY_USER_HOME", "") or os.path.expanduser("~")
user_dirs = ["/opt/tailscale", os.path.join(userHome, ".nix-profile/bin")]
current_path = os.environ["PATH"].split(":")
new_path = ":".join(
    current_path + [user_dir for user_dir in user_dirs if user_dir not in current_path]
)
os.environ["PATH"] = new_path
# Setup backend logger
logger.setLevel(logging.INFO)  # can be changed to logging.DEBUG for debugging issues
logger.info("[backend] Settings path: {}".format(settingsDir))

TIMEOUT = 10


async def run(*args):
    """Run a tailscale command without blocking the event loop.

    Returns (returncode, stdout, stderr); returncode is None if it timed out.
    """
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.error(f"Timed out: {' '.join(args)}")
        return None, "", ""
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def user_exists(name):
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def clean_custom_flags(custom_flags):
    """Split the user's custom flags, dropping options that would break the plugin.

    --reset is dropped because it wipes every preference the command does not
    mention (including the operator, which is what lets this plugin work without
    root). --operator=<user> is dropped when that user does not exist, since older
    versions defaulted to --operator=deck, which is wrong on Bazzite and other distros.
    """
    flags = []
    for flag in (custom_flags or "").split():
        if flag == "--reset":
            logger.info("Ignoring custom flag --reset")
            continue
        if flag.startswith("--operator="):
            name = flag.split("=", 1)[1]
            if not user_exists(name):
                logger.info(f"Ignoring {flag}: no such user")
                continue
        flags.append(flag)
    return flags


async def tailscale_status():
    rc, out, err = await run("tailscale", "status")
    if rc != 0:
        return None
    return out


class Plugin:
    async def up(
        self,
        node_ip="",
        allow_lan_access=True,
        custom_flags="",
        login_server="",
    ):
        """
        Bring up the Tailscale connection, then apply the exit node and flags.

        Unlike `tailscale up --reset`, this only changes the settings the panel
        controls, so other preferences (operator, hostname, DNS, routes) survive.

        Args:
            node_ip (str): The IP address of the exit node.
            allow_lan_access (bool): Whether to allow LAN access.
            login_server (str): Tailscale login server url
            custom_flags (str): User defined flags (applied with `tailscale set`)
        Returns:
            bool: True if the Tailscale connection is successfully brought up, False otherwise.
        """
        try:
            allow_lan_access = bool(allow_lan_access)
            node_ip = str(node_ip).split()[0] if node_ip else ""

            up_cmd = ["tailscale", "up"]
            if login_server:
                up_cmd.append(f"--login-server={login_server}")
            logger.info(f"Tailscale up with command: {' '.join(up_cmd)}")
            rc, _, err = await run(*up_cmd)
            if rc != 0:
                logger.error(f"tailscale up failed (rc={rc}): {err.strip()}")
                return False

            set_cmd = [
                "tailscale",
                "set",
                f"--exit-node={node_ip}",
                f"--exit-node-allow-lan-access={'true' if node_ip and allow_lan_access else 'false'}",
            ] + clean_custom_flags(custom_flags)
            logger.info(f"Tailscale set with command: {' '.join(set_cmd)}")
            rc, _, err = await run(*set_cmd)
            if rc != 0:
                logger.error(f"tailscale set failed (rc={rc}): {err.strip()}")
                return False
            return True
        except Exception as e:
            logger.error(f"up: {e}")
            return False

    async def down(self):
        """
        Bring down the Tailscale connection.

        Returns:
            bool: True if the Tailscale connection is successfully brought down, False otherwise.
        """
        try:
            rc, _, err = await run("tailscale", "down")
            if rc != 0:
                logger.error(f"tailscale down failed (rc={rc}): {err.strip()}")
            return rc == 0
        except Exception as e:
            logger.error(f"down: {e}")
            return False

    async def get_tailscale_state(self):
        """
        Get the state of the Tailscale connection.

        Returns:
            bool: True if the Tailscale connection is active, False otherwise.
        """
        try:
            return await tailscale_status() is not None
        except Exception as e:
            logger.error(f"get_tailscale_state: {e}")
            return False

    async def get_tailscale_exit_node_ip_list(self):
        """
        Get the exit nodes available on the tailnet.

        Returns:
            list: "IP (name)" for each peer offering an exit node.
        """
        try:
            output = await tailscale_status()
            if output is None:
                return []
            lines = [elem for elem in output.splitlines() if len(elem) != 0]
            ip_pattern = r"\b(?:\d{1,3}\.){3}\d{1,3}\b"
            # over-engineered regex to avoid matching "exit node" in the middle of a line
            node_pattern = ip_pattern + r".*(-|offline|online|active|idle).*exit node"
            return [
                f"{re.findall(ip_pattern, line)[0]} ({line.split()[1]})"
                for line in lines
                if re.search(node_pattern, line)
            ]
        except Exception as e:
            logger.error(f"get_tailscale_exit_node_ip_list: {e}")
            return []

    async def get_tailscale_device_status(self):
        """
        Get the status of Tailscale devices.

        Returns:
            dict: A dictionary containing the name and status of Tailscale devices.
        """
        try:
            output = await tailscale_status()
            output_dict = {"name": [], "status": []}
            if output is None:
                return output_dict
            for line in output.splitlines():
                parts = line.split()
                # check if first part is an ip address
                if len(parts) < 5 or not parts[0].count(".") == 3:
                    continue
                output_dict["name"].append(parts[1])
                output_dict["status"].append(parts[4].replace(";", ""))
            # This is polled while the panel is open; only log at DEBUG level.
            logger.debug(output_dict)
            return output_dict
        except Exception as e:
            logger.error(f"get_tailscale_device_status: {e}")
            return {"name": [], "status": []}
