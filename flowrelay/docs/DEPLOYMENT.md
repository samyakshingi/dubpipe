# Installation & Deployment Guide (`DEPLOYMENT.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Deployment Environment Overview
This application is designed specifically to run continuously on an "always-on" Windows laptop acting as a home server. It does not require Docker, Linux, or a remote VPS. Deployment focuses on running the Python processes persistently and establishing the secure Cloudflare tunnel from a residential network.

## 2. Prerequisites
Before installing the application, ensure the host Windows machine has the following tools installed:
* **Python 3.12+**: Ensure "Add Python to PATH" is checked during installation.
* **Git for Windows**: For cloning the repository.
* **FFmpeg**: Download the Windows build, extract it, and add the `bin` folder to your System Environment Variables `PATH`.
* **Cloudflared**: Download the `cloudflared-windows-amd64.exe` binary from the official Cloudflare GitHub repository and place it in a dedicated folder (e.g., `C:\cloudflared\`).

## 3. Initial Setup & Installation

### 3.1 Clone and Environment Setup
Open PowerShell or Command Prompt as Administrator and execute:
```cmd
# 1. Clone the repository
git clone https://github.com/yourusername/telegram-instagram-automation.git
cd telegram-instagram-automation

# 2. Create a virtual environment
python -m venv venv

# 3. Activate the virtual environment
venv\Scripts\activate

# 4. Install dependencies
pip install -r requirements.txt

```

### 3.2 Directory Initialization

The application requires specific folders to manage state and media. Run the following command (or create them manually):

```cmd
mkdir downloads logs sessions database

```

## 4. Configuration (`.env`)

Create a `.env` file in the root directory. Populate it with your specific credentials:

```ini
# --- TELEGRAM CREDENTIALS ---
TG_API_ID=your_api_id_here
TG_API_HASH=your_api_hash_here
# Comma-separated list of group/channel IDs to monitor
TG_TARGET_CHATS=-1001234567890,-1009876543210

# --- INSTAGRAM GRAPH API ---
IG_USER_ID=your_ig_professional_account_id
# 60-day Long-Lived Access Token
IG_ACCESS_TOKEN=your_meta_long_lived_token

# --- NOTIFICATION BOT ---
TG_BOT_TOKEN=your_botfather_token
TG_ADMIN_CHAT_ID=your_personal_telegram_user_id

# --- NETWORK BRIDGE ---
# Note: This changes whenever cloudflared restarts
TUNNEL_URL=https://placeholder.trycloudflare.com

```

## 5. Bootstrapping the Application

### 5.1 Step 1: The Cloudflare Tunnel

Before running the Python script, you must expose the local HTTP server port (8000).

1. Open a new Command Prompt window.
2. Navigate to your `cloudflared` directory.
3. Run: `cloudflared tunnel --url http://localhost:8000`
4. Copy the generated `https://[random-words].trycloudflare.com` URL.
5. Paste this URL into your `.env` file under `TUNNEL_URL`.
*Note: This Command Prompt window must remain open.*

### 5.2 Step 2: First-Run Authentication (Interactive)

Because Telethon requires a one-time password (OTP) sent to your Telegram app for its initial login, the very first run must be done interactively.

1. Return to your main PowerShell window (with the `venv` activated).
2. Run: `python main.py`
3. Watch the console. Telethon will pause and prompt you to enter your phone number and the OTP code.
4. Once authenticated, a `client.session` file is permanently saved in the `sessions/` folder.
5. Press `Ctrl+C` to stop the script cleanly.

## 6. Continuous Execution (Always-On Setup)

To ensure the bot survives accidental terminal closures or Windows reboots, wrap the execution in a batch script.

### 6.1 Run Script (`start_bot.bat`)

Create a file named `start_bot.bat` in the project root:

```bat
@echo off
echo Starting Telegram-to-Instagram Engine...

:: Start the Python Engine
call venv\Scripts\activate
python main.py

pause

```

### 6.2 Managing the Two Windows

For daily operation, your Windows laptop will have two minimized console windows running:

1. **The Cloudflared Tunnel** (Routing internet traffic to your machine).
2. **The `start_bot.bat` Window** (Running the Telethon listener, Local HTTP Server, and APScheduler).

### 6.3 Handling Windows Restarts

If the Windows laptop reboots:

1. You must restart `cloudflared`.
2. Because it generates a *new* Quick Tunnel URL, you must update the `.env` file with the new URL.
3. Execute `start_bot.bat` again.

*(Note: For V1, using a free Quick Tunnel is recommended. If updating the URL manually after a reboot becomes tedious, you can purchase a cheap $2 domain name and bind it to Cloudflare to establish a permanent, persistent tunnel URL that never changes.)*
