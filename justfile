# Check for uv installation
check-uv:
    #!/usr/bin/env sh
    if ! command -v uv >/dev/null 2>&1; then
        echo "uv is not installed or not found in expected locations."
        case "$(uname)" in
            "Darwin")
                echo "To install uv on macOS, run one of:"
                echo "• brew install uv"
                echo "• curl -LsSf https://astral.sh/uv/install.sh | sh"
                ;;
            "Linux")
                echo "To install uv, run:"
                echo "• curl -LsSf https://astral.sh/uv/install.sh | sh"
                ;;
            *)
                echo "To install uv, visit: https://github.com/astral-sh/uv"
                ;;
        esac
        exit 1
    fi

# Get setup as a new developer
setup: check-uv
    uv run pre-commit install

# Run tests
test:
    uv run --all-packages --frozen pytest -xvs tests

# Run tests against the newest versions pyproject.toml allows, as the hosted server installs them
test-unlocked:
    #!/usr/bin/env sh
    set -eu
    venv="$(mktemp -d)/venv"
    uv venv --python 3.12 "$venv"
    uv pip install --python "$venv" .
    # Hold the runtime versions in place while adding the test tools.
    uv pip freeze --python "$venv" --exclude prefect-mcp > "$venv/runtime.txt"
    uv pip install --python "$venv" --constraint "$venv/runtime.txt" pytest pytest-asyncio pydantic-ai-slim
    "$venv/bin/python" -m pytest -xvs tests --ignore tests/docs_mcp

# Run linting
lint:
    uv run --all-packages --frozen ruff check --fix

# Run ty type checker on all files
typecheck:
    uv run --all-packages --frozen ty check

# Run evals with optional pytest arguments
evals *args:
    uv run --frozen pytest -xvs evals {{args}}

# Copy context to clipboard
copy-context:
    uvx --with-editable . --refresh-package copychat copychat@latest src/ README.md -v