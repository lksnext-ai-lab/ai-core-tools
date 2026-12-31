#!/bin/sh
# ============================================================================
# MATTIN AI - Runtime Configuration Generator
# ============================================================================
# Este script genera la configuración de runtime para el frontend
# Se ejecuta al iniciar el contenedor de Docker (antes de Nginx)
# ============================================================================

set -e

CONFIG_FILE="/usr/share/nginx/html/config.js"

echo "=========================================="
echo "Generating runtime configuration..."
echo "=========================================="

# Escapa un valor para una cadena de JavaScript entre comillas dobles
js_escape() {
  printf '%s' "$1" | tr -d '\r\n' | sed 's/\\/\\\\/g; s/"/\\"/g'
}

# Generar archivo de configuración
cat > "$CONFIG_FILE" <<EOF
// Auto-generated runtime configuration
// Generated at: $(date -u +"%Y-%m-%dT%H:%M:%SZ")
window.__RUNTIME_CONFIG__ = {
  VITE_API_BASE_URL: "$(js_escape "${VITE_API_BASE_URL-http://localhost:8000}")",
  VITE_OIDC_ENABLED: "$(js_escape "${VITE_OIDC_ENABLED:-false}")",
  VITE_OIDC_PROVIDER: "$(js_escape "${VITE_OIDC_PROVIDER:-}")",
  VITE_OIDC_PROVIDER_NAME: "$(js_escape "${VITE_OIDC_PROVIDER_NAME:-}")",
  VITE_OIDC_AUTHORITY: "$(js_escape "${VITE_OIDC_AUTHORITY:-}")",
  VITE_OIDC_CLIENT_ID: "$(js_escape "${VITE_OIDC_CLIENT_ID:-}")",
  VITE_OIDC_REDIRECT_URI: "$(js_escape "${VITE_OIDC_REDIRECT_URI:-}")",
  VITE_OIDC_SCOPE: "$(js_escape "${VITE_OIDC_SCOPE:-openid profile email}")",
  VITE_OIDC_AUDIENCE: "$(js_escape "${VITE_OIDC_AUDIENCE:-}")",
  VITE_ORGANIZATION_NAME: "$(js_escape "${VITE_ORGANIZATION_NAME:-}")",
  VITE_ORGANIZATION_LOGO: "$(js_escape "${VITE_ORGANIZATION_LOGO:-}")"
};
EOF

echo "Runtime configuration:"
echo "  - API URL: ${VITE_API_BASE_URL-http://localhost:8000}"
echo "  - OIDC Enabled: ${VITE_OIDC_ENABLED:-false}"

if [ "${VITE_OIDC_ENABLED:-false}" = "true" ]; then
  echo "  - OIDC Provider: ${VITE_OIDC_PROVIDER:-entra (default)}"
  echo "  - OIDC Authority: ${VITE_OIDC_AUTHORITY:-NOT SET}"
  echo "  - OIDC Client ID: ${VITE_OIDC_CLIENT_ID:-NOT SET}"
  
  case "$(printf '%s' "${VITE_OIDC_PROVIDER:-entra}" | tr '[:upper:]' '[:lower:]')" in
    generic)
      case "$VITE_OIDC_AUTHORITY" in
        https://login.microsoftonline.com/*) echo "⚠️  WARNING: VITE_OIDC_PROVIDER is 'generic', but VITE_OIDC_AUTHORITY is a Microsoft address. After moving to another provider, clear the old VITE_OIDC_* values." ;;
      esac ;;
    entra)
      case "$VITE_OIDC_AUTHORITY" in
        ""|https://login.microsoftonline.com/*) ;;
        *) echo "⚠️  WARNING: VITE_OIDC_PROVIDER is 'entra', but VITE_OIDC_AUTHORITY is not a Microsoft address. Use 'generic' for other providers." ;;
      esac ;;
    *) echo "⚠️  WARNING: VITE_OIDC_PROVIDER must be 'entra' or 'generic'. The browser will use 'entra'." ;;
  esac

  # Validar configuración OIDC
  if [ -z "$VITE_OIDC_AUTHORITY" ] || [ -z "$VITE_OIDC_CLIENT_ID" ]; then
    echo ""
    echo "⚠️  WARNING: OIDC is enabled but VITE_OIDC_AUTHORITY or VITE_OIDC_CLIENT_ID is not set!"
    echo "    Authentication may not work correctly."
  fi
fi

echo "=========================================="
echo "Configuration saved to: $CONFIG_FILE"
echo "=========================================="
