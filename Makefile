.PHONY: ci install lint format type test cov build qr run kill deploy update clean nuke prune

# Install dependencies (fails if the lockfile does not match pyproject.toml)
# Default: all groups (dev + build). DEPLOY=1: runtime only
ci:
	uv sync --locked $(if $(DEPLOY),--no-dev,--group build) --no-install-project

# Install dependencies (update lockfile)
# Default: all groups (dev + build). DEPLOY=1: runtime only
install:
	uv sync $(if $(DEPLOY),--no-dev,--group build) --no-install-project

# Run linting
lint:
	uv run ruff check .
	uv run ruff format --check .

# Format code
format:
	uv run ruff check --fix .
	uv run ruff format .

# Run type checking
type:
	uv run ty check src tests

# Run tests
test:
	uv run pytest tests/ -v

# Run tests with coverage
cov:
	uv run pytest tests/ -v --cov --cov-report=term-missing

# Build Docker image
build:
	./scripts/build.sh

# Generate QR codes
qr:
	uv run python scripts/qr.py

# Run Docker container without the VPN. scripts/run.sh alone starts it with the VPN
run:
	VPN_USER="" VPN_PASS="" VPN=false scripts/run.sh

# Stop Docker container gracefully
kill:
	./scripts/kill.sh

# Deploy to AWS (use DRY=1 for dry-run)
deploy:
	DRY_RUN=$(if $(DRY),true,false) ./scripts/deploy.sh

# Update client versions from GitHub releases
update:
	uv run python scripts/update.py

# Clean build artifacts
clean:
	rm -rf .venv .pytest_cache __pycache__ .ruff_cache
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

# Delete the chain data of Prysm, and of Geth on mainnet (Hoodi's is in ~/.ethereum/hoodi)
nuke:
	sudo rm -rf ~/.ethereum/geth/chaindata
	sudo rm -rf ~/.eth2/beaconchaindata

# Delete every local branch except master, merged or not
prune:
	git branch | grep -v "master" | xargs git branch -D
