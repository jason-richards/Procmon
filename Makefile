# =============================================================================
# Makefile for procmon (Process Monitor + Daily Watcher Service)
#
# Quick start:
#   make build          # local dev: create .venv and install deps
#   make run            # run locally out of .venv (foreground, for testing)
#   sudo make install   # deploy to /opt/procmon, set up systemd, start service
#   make status         # check the running service
#   make logs           # tail service logs
#
# Requires: python3, python3-venv (Debian/Ubuntu: apt install python3-venv),
#           systemd (for install/uninstall/service targets).
# =============================================================================

APP_NAME        := procmon
PYTHON          := python3

# --- Local development build ------------------------------------------------
BUILD_VENV      := .venv
REQUIREMENTS    := requirements.txt
APP_SRC         := app.py

# --- Installed (system) locations -------------------------------------------
INSTALL_DIR     := /opt/$(APP_NAME)
VENV_DIR        := $(INSTALL_DIR)/venv
DATA_DIR        := /var/lib/$(APP_NAME)
LOG_DIR         := /var/log/$(APP_NAME)
CONFIG_DIR      := /etc/$(APP_NAME)
ENV_FILE        := $(CONFIG_DIR)/$(APP_NAME).env
SYSTEMD_DIR     := /etc/systemd/system
SERVICE_NAME    := $(APP_NAME).service
SERVICE_FILE    := $(SYSTEMD_DIR)/$(SERVICE_NAME)

# Service identity. procmon needs visibility into (and kill rights over)
# processes belonging to any Linux user, so it runs as root by default.
# Override at your own risk, e.g.: sudo make install SERVICE_USER=procmon SERVICE_GROUP=procmon
SERVICE_USER    := root
SERVICE_GROUP   := root

# Seed values written into $(ENV_FILE) on first install only. Editing the
# env file afterwards (or re-running install) is the way to change these
# later -- install never overwrites an existing env file.
PORT            := 8000
POLL_INTERVAL   := 10
KILL_GRACE_SECS := 5

.DEFAULT_GOAL   := help
.PHONY: all help build venv run clean \
        install reinstall uninstall purge check-root write-systemd-unit \
        start stop restart status logs enable disable

# -----------------------------------------------------------------------------
# Help
# -----------------------------------------------------------------------------
help:
	@echo "procmon Makefile"
	@echo ""
	@echo "  make build        create local .venv and install pip dependencies (dev)"
	@echo "  make run          run the app locally out of .venv (foreground)"
	@echo "  make clean        remove local .venv"
	@echo ""
	@echo "  sudo make install     install app + venv to $(INSTALL_DIR),"
	@echo "                        configure and start the systemd service"
	@echo "  sudo make reinstall   redeploy app code/deps only (keeps config + data)"
	@echo "  sudo make uninstall   stop service, remove app (keeps $(DATA_DIR) + $(CONFIG_DIR))"
	@echo "  sudo make purge       uninstall AND delete data + config (irreversible)"
	@echo ""
	@echo "  make start|stop|restart|status|logs|enable|disable   manage the systemd service"

all: build

# -----------------------------------------------------------------------------
# Local development build
# -----------------------------------------------------------------------------
$(BUILD_VENV)/bin/activate:
	$(PYTHON) -m venv $(BUILD_VENV)
	$(BUILD_VENV)/bin/pip install --upgrade pip

venv: $(BUILD_VENV)/bin/activate

build: venv $(REQUIREMENTS)
	$(BUILD_VENV)/bin/pip install -r $(REQUIREMENTS)
	@echo ">> Build complete. Activate with: source $(BUILD_VENV)/bin/activate"

run: build
	$(BUILD_VENV)/bin/python $(APP_SRC)

clean:
	rm -rf $(BUILD_VENV) __pycache__ *.pyc

# -----------------------------------------------------------------------------
# System installation
# -----------------------------------------------------------------------------
check-root:
	@if [ "$$(id -u)" != "0" ]; then \
		echo "Error: this target must be run as root (try: sudo make install)"; \
		exit 1; \
	fi

install: check-root $(APP_SRC) $(REQUIREMENTS) $(ENV_FILE)
	@echo ">> Installing $(APP_NAME) to $(INSTALL_DIR)"
	install -d -m 755 $(INSTALL_DIR)
	install -m 644 $(APP_SRC) $(INSTALL_DIR)/$(APP_SRC)
	install -m 644 $(REQUIREMENTS) $(INSTALL_DIR)/$(REQUIREMENTS)

	@echo ">> Creating virtual environment at $(VENV_DIR)"
	$(PYTHON) -m venv $(VENV_DIR)
	$(VENV_DIR)/bin/pip install --upgrade pip -q
	$(VENV_DIR)/bin/pip install -r $(INSTALL_DIR)/$(REQUIREMENTS) -q

	@echo ">> Creating data directory $(DATA_DIR)"
	install -d -m 750 -o $(SERVICE_USER) -g $(SERVICE_GROUP) $(DATA_DIR)

	@echo ">> Creating log directory $(LOG_DIR)"
	install -d -m 750 -o $(SERVICE_USER) -g $(SERVICE_GROUP) $(LOG_DIR)

	$(MAKE) write-systemd-unit

	@echo ">> Reloading systemd and starting $(SERVICE_NAME)"
	systemctl daemon-reload
	systemctl enable $(SERVICE_NAME)
	systemctl restart $(SERVICE_NAME)
	@echo ">> Done. Check status with: make status"

# Redeploy app code + deps only. Never touches the env file, data directory,
# or an existing systemd unit's ownership -- safe to run repeatedly.
reinstall: check-root $(APP_SRC) $(REQUIREMENTS)
	@echo ">> Reinstalling $(APP_NAME) app code (config and data left untouched)"
	install -d -m 755 $(INSTALL_DIR)
	install -m 644 $(APP_SRC) $(INSTALL_DIR)/$(APP_SRC)
	install -m 644 $(REQUIREMENTS) $(INSTALL_DIR)/$(REQUIREMENTS)
	$(VENV_DIR)/bin/pip install -r $(INSTALL_DIR)/$(REQUIREMENTS) -q
	systemctl restart $(SERVICE_NAME)
	@echo ">> Done."

# Env file is a real file-target: only generated if it doesn't already
# exist, so re-running `make install` never clobbers a secret token or any
# config you've since edited by hand.
$(ENV_FILE):
	@echo ">> Generating $(ENV_FILE) with a freshly generated secret token"
	install -d -m 750 -o $(SERVICE_USER) -g $(SERVICE_GROUP) $(CONFIG_DIR)
	@SECRET=$$( (openssl rand -hex 32 2>/dev/null) || $(PYTHON) -c "import secrets; print(secrets.token_hex(32))" ); \
	printf '%s\n' \
	"# procmon environment configuration" \
	"# Generated by 'make install' on $$(date -u +%FT%TZ) -- edit freely, this file is not overwritten on reinstall" \
	"PROCMON_SECRET_TOKEN=$$SECRET" \
	"PROCMON_DATA_FILE=$(DATA_DIR)/$(APP_NAME)_data.json" \
	"PROCMON_LOG_DIR=$(LOG_DIR)" \
	"# PROCMON_TIMEZONE=America/Los_Angeles   # optional: IANA tz name governing when the daily usage quota resets; defaults to system local time" \
	"PROCMON_HOST=0.0.0.0" \
	"PROCMON_PORT=$(PORT)" \
	"PROCMON_POLL_INTERVAL=$(POLL_INTERVAL)" \
	"PROCMON_KILL_GRACE_SECONDS=$(KILL_GRACE_SECS)" \
	> $(ENV_FILE)
	chmod 600 $(ENV_FILE)
	chown $(SERVICE_USER):$(SERVICE_GROUP) $(ENV_FILE)

# systemd unit is regenerated on every install so it always reflects the
# current Makefile settings (paths, service user, etc).
write-systemd-unit:
	@echo ">> Writing systemd unit to $(SERVICE_FILE)"
	printf '%s\n' \
	"[Unit]" \
	"Description=Process Monitor + Daily Watcher Service" \
	"After=network.target" \
	"" \
	"[Service]" \
	"Type=simple" \
	"User=$(SERVICE_USER)" \
	"Group=$(SERVICE_GROUP)" \
	"WorkingDirectory=$(INSTALL_DIR)" \
	"EnvironmentFile=-$(ENV_FILE)" \
	"ExecStart=$(VENV_DIR)/bin/python $(INSTALL_DIR)/$(APP_SRC)" \
	"Restart=on-failure" \
	"RestartSec=5" \
	"PrivateTmp=true" \
	"ReadWritePaths=$(DATA_DIR) $(LOG_DIR)" \
	"StandardOutput=file:$(LOG_DIR)/$(APP_NAME)-output.log" \
	"StandardError=file:$(LOG_DIR)/$(APP_NAME)-error.log" \
	"" \
	"[Install]" \
	"WantedBy=multi-user.target" \
	> $(SERVICE_FILE)
	chmod 644 $(SERVICE_FILE)

# -----------------------------------------------------------------------------
# Service management
# -----------------------------------------------------------------------------
start:
	systemctl start $(SERVICE_NAME)

stop:
	systemctl stop $(SERVICE_NAME)

restart:
	systemctl restart $(SERVICE_NAME)

status:
	systemctl status $(SERVICE_NAME) --no-pager

enable:
	systemctl enable $(SERVICE_NAME)

disable:
	systemctl disable $(SERVICE_NAME)

logs:
	journalctl -u $(SERVICE_NAME) -f

# -----------------------------------------------------------------------------
# Removal
# -----------------------------------------------------------------------------
uninstall: check-root
	@echo ">> Stopping and disabling $(SERVICE_NAME)"
	-systemctl stop $(SERVICE_NAME)
	-systemctl disable $(SERVICE_NAME)
	rm -f $(SERVICE_FILE)
	systemctl daemon-reload
	rm -rf $(INSTALL_DIR)
	@echo ">> $(APP_NAME) app removed."
	@echo ">> Data ($(DATA_DIR)), logs ($(LOG_DIR)), and config ($(CONFIG_DIR)) were left in place -- run 'make purge' to remove those too."

purge: uninstall
	rm -rf $(DATA_DIR) $(LOG_DIR) $(CONFIG_DIR)
	@echo ">> $(APP_NAME) fully purged."
