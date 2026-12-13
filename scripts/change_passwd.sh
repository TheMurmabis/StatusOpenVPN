#!/bin/bash

SERVICE="StatusOpenVPN"
UNIT_FILE="/etc/systemd/system/$SERVICE.service"
SCRIPT_DIR=$(dirname "$(readlink -f "$0")")

run_as_root() {
    if [[ "$EUID" -eq 0 ]]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo "$@"
    else
        echo "Error: sudo is not installed. Run this script as root." >&2
        exit 1
    fi
}

echo "Activating virtual environment..."
source "$SCRIPT_DIR/../venv/bin/activate"

echo "You are about to change the admin password. Please make sure you remember the new password."
read -p "Do you want to proceed? (Y/N): " confirm

if [[ "$confirm" =~ ^[Yy]$ ]]; then
    ADMIN_PASS=$(PYTHONPATH="$SCRIPT_DIR/.." python3 -c "from main import change_admin_password; change_admin_password()")
    NEW_KEY=$(openssl rand -hex 32)

    if grep -qE '^[[:space:]]*Environment="?SECRET_KEY=' "$UNIT_FILE"; then
        run_as_root sed -i -E \
            "s|^[[:space:]]*Environment=\"?SECRET_KEY=[^\"]*\"?[[:space:]]*$|Environment=\"SECRET_KEY=$NEW_KEY\"|" \
            "$UNIT_FILE"
    elif grep -qE '^[[:space:]]*Environment="?PATH=' "$UNIT_FILE"; then
        run_as_root sed -i "/^[[:space:]]*Environment=\"\?PATH=/a Environment=\"SECRET_KEY=$NEW_KEY\"" "$UNIT_FILE"
    else
        run_as_root sed -i "/^[[:space:]]*\[Service\][[:space:]]*$/a Environment=\"SECRET_KEY=$NEW_KEY\"" "$UNIT_FILE"
    fi
    run_as_root systemctl daemon-reload
    run_as_root systemctl restart $SERVICE

    echo -e "Admin password successfully changed to: \e[32m$ADMIN_PASS\e[0m"
else
    echo "Password change canceled."
fi
