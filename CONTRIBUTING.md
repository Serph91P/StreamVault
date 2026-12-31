# Contributing to StreamVault

Thank you for your interest in contributing to StreamVault! This document provides guidelines and information for contributors.

## Table of Contents

- [Code of Conduct](#code-of-conduct)
- [Getting Started](#getting-started)
- [Development Setup](#development-setup)
- [Making Changes](#making-changes)
- [Submitting Changes](#submitting-changes)
- [Code Style](#code-style)
- [Testing](#testing)
- [Documentation](#documentation)

## Code of Conduct

By participating in this project, you agree to maintain a respectful and inclusive environment for everyone. Please be kind, considerate, and constructive in all interactions.

## Getting Started

### Prerequisites

- Python 3.14.x and [uv](https://docs.astral.sh/uv/getting-started/installation/) for the backend. The Python lockfile targets 3.14 only.
- Node.js 24.24.0 or a newer 24.x release, with npm, for the frontend (matching CI's `^24.24.0`).
- Git.
- FFmpeg on `PATH` for recording, playback, and media tests. Docker and Docker Compose are only needed for container-based workflows.

### Fork and Clone

1. Fork the repository on GitHub
2. Clone your fork locally:
```bash
git clone https://github.com/yourusername/StreamVault.git
cd StreamVault
```

## Development Setup

### Backend Setup

Run the backend commands from the repository root. The examples use Bash on Linux or macOS.

1. **Install locked dependencies** (including the development and test groups):
   ```bash
   uv sync --locked --all-groups --python 3.14
   ```

2. **Activate the environment** in each backend shell:
   ```bash
   source "${UV_PROJECT_ENVIRONMENT:-.venv}/bin/activate"
   ```
   `uv` uses `.venv` by default. If you set `UV_PROJECT_ENVIRONMENT` before
   syncing, use an absolute path to a virtual environment dedicated to this checkout.
   You can run the [backend smoke test](#backend-smoke-test) now, before configuring the app.

3. **Prepare a development database** on a dedicated, non-production PostgreSQL
   instance already reachable from the host running Python. Use the PostgreSQL
   major version of the image pinned at `services.db.image` in this checkout's
   [development Compose file](docker/docker-compose.dev.yml).
   Create a database and give the development
   role permission to create and modify its schema. Do not use shared or production data.

   `db` in `docker/docker-compose.dev.yml` is reachable as `db:5432` on the Compose
   network, but has no published host port. It is not the database endpoint for
   host Python; do not add a port mapping for this setup. There is no root Compose file.

4. **Configure the app**: copy `.env.example` to `.env` if you do not already have
   one, and edit it for local development. Set `DATABASE_URL` to the host-reachable
   development database, including its database name, and ensure the shell does
   not export a conflicting `DATABASE_URL`. The sample's `POSTGRES_*` variables do
   not identify a host endpoint. Set `ENVIRONMENT=development` and `BASE_URL` to
   `http://127.0.0.1:8000` for the server below. Replace the sample Twitch
   credentials with your development app's `TWITCH_APP_ID` and `TWITCH_APP_SECRET`;
   both settings are required. Set `RECORDING_DIRECTORY` and `ARTWORK_BASE_PATH`
   to absolute local paths writable by the user running Python. Before starting
   the server in step 6, set `LOGS_BASE_DIR` to a writable local directory (for
   example, `LOGS_BASE_DIR=./logs` when running from the repository root) so the
   app does not fall back to `/app/logs`. Never commit `.env`.

5. **Run migrations**:
```bash
python -m app.migrations_init
```

6. **Start development server**:
```bash
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### Frontend Setup

1. **Navigate to the frontend directory** from the repository root in a separate terminal:
```bash
cd app/frontend
```

2. **Install from the lockfile**:
```bash
npm ci
```

3. **Start the frontend with mock data** for UI work without a running backend:
```bash
npm run dev:mock
```

## Making Changes

### Branch Naming

Use descriptive branch names:
- `feature/add-youtube-support`
- `bugfix/fix-audio-sync`
- `docs/update-api-reference`
- `refactor/improve-error-handling`

### Commit Messages

Follow conventional commit format:
```
type(scope): description

[optional body]

[optional footer]
```

Examples:
- `feat(api): add YouTube platform support`
- `fix(recording): resolve audio sync issues with proxy`
- `docs(readme): update installation instructions`
- `refactor(frontend): simplify video player component`

## Submitting Changes

### Pull Request Process

1. **Create a feature branch**:
```bash
git checkout -b feature/your-feature-name
```

2. **Make your changes** following the code style guidelines

3. **Test your changes** thoroughly

4. **Commit your changes**:
```bash
git add .
git commit -m "feat: add your feature description"
```

5. **Push to your fork**:
```bash
git push origin feature/your-feature-name
```

6. **Create a Pull Request** on GitHub

### Pull Request Guidelines

- **Clear Title**: Use a descriptive title
- **Detailed Description**: Explain what changes you made and why
- **Link Issues**: Reference any related issues
- **Screenshots**: Include screenshots for UI changes
- **Testing**: Describe how you tested your changes

## Code Style

### Python (Backend)

- Follow **PEP 8** style guidelines
- Use **Black** for code formatting
- Use **isort** for import sorting
- Maximum line length: 88 characters

```bash
# Format code
black app/
isort app/

# Check style
flake8 app/
```

### JavaScript/Vue.js (Frontend)

- Follow **ESLint** configuration
- Use **Prettier** for code formatting
- Use **TypeScript** where possible

```bash
# Format code
npm run format

# Check style
npm run lint
```

### General Guidelines

- **Clear variable names**: Use descriptive names
- **Comments**: Add comments for complex logic
- **Error handling**: Always handle errors gracefully
- **Type hints**: Use type hints in Python code
- **Documentation**: Update documentation for new features

## Testing

### Backend Smoke Test

Run from the repository root with the backend environment activated. Use a clean
shell and a checkout without an app `.env` or exported app settings. This test
uses temporary SQLite databases and needs no running app, PostgreSQL, or Twitch
credentials.

```bash
python -m pytest -q tests/test_migration_foundation.py
```

For broader local coverage, use `python -m pytest tests/ --cov=app` in the same
clean environment with FFmpeg on `PATH`. This is not a substitute for the opt-in PostgreSQL checks.

### Optional PostgreSQL Tests

For each run, use a freshly created, empty, disposable PostgreSQL database that
you own, never the development database or an existing deployment. The recording
contract tests create and drop tables. Give the database a name starting with
`streamvault_test_` and connect as its owner, a dedicated role with exactly the
same name as the database.

Use a clean shell and a checkout without an app `.env` or exported app settings.
Set `STREAMVAULT_POSTGRES_TEST_URL` to the test database's SQLAlchemy
`postgresql+psycopg://` URL, including its database name, with a literal loopback
IP (`127.0.0.1` or `[::1]` in the URL) and no query options. Set
`STREAMVAULT_POSTGRES_TEST_DISPOSABLE` to the exact database name to explicitly
confirm it is your empty disposable database. Neither setting belongs in your
development `.env`. Run from the repository root with the backend environment
activated:

```bash
STREAMVAULT_POSTGRES_TEST_URL="${STREAMVAULT_POSTGRES_TEST_URL:?Set the disposable PostgreSQL test URL first}" \
STREAMVAULT_POSTGRES_TEST_DISPOSABLE="${STREAMVAULT_POSTGRES_TEST_DISPOSABLE:?Confirm the exact disposable PostgreSQL database name first}" \
  python -m pytest -q tests/test_recording_postgres_contract.py
```

The command does not start pytest unless both settings are non-empty. If pytest
collects the recording contract tests directly without the URL, their fixture
skips them; a skip is not PostgreSQL coverage. The
[Tests workflow](.github/workflows/test.yml) separately runs Docker integration
checks with a built application image and fresh PostgreSQL.

### Frontend Tests

From the repository root, enter `app/frontend`. After `npm ci`, run the focused
unit test:

```bash
cd app/frontend
npm run test:unit -- tests/unit/adminCleanup.spec.ts
```

Run `npm run test:unit` without a file argument for the full frontend unit suite.

The browser suite is optional. From `app/frontend`, install the Playwright
browsers and their system dependencies first; the default suite builds and
serves a mock-data frontend on loopback.

```bash
npx playwright install --with-deps
npm run test:e2e
```

## Documentation

### API Documentation

- API documentation is auto-generated from FastAPI schemas
- Update docstrings and type hints for new endpoints
- Test API endpoints in the interactive docs at `/docs`

### User Documentation

- Update relevant sections in `README.md`
- Add new configuration options to the documentation
- Include examples for new features

### Code Documentation

- Add docstrings to all functions and classes
- Include parameter descriptions and return types
- Provide usage examples for complex functions

## Reporting Issues

### Bug Reports

Include the following information:
- **Environment**: OS, Python version, Docker version
- **Steps to reproduce**: Clear step-by-step instructions
- **Expected behavior**: What should happen
- **Actual behavior**: What actually happens
- **Logs**: Relevant log output
- **Screenshots**: If applicable

### Feature Requests

Include the following information:
- **Use case**: Why is this feature needed?
- **Proposed solution**: How should it work?
- **Alternatives**: Any alternative solutions considered?
- **Additional context**: Any other relevant information

## Labels

We use the following labels for issues and PRs:

- `bug`: Something isn't working
- `enhancement`: New feature or request
- `documentation`: Documentation improvements
- `good first issue`: Good for newcomers
- `help wanted`: Extra attention is needed
- `question`: Further information is requested
- `wontfix`: This will not be worked on

## Areas for Contribution

We welcome contributions in these areas:

### High Priority
- **Bug fixes**: Always appreciated!
- **Documentation**: Improve existing docs or add new ones
- **Testing**: Add tests for uncovered code
- **Performance**: Optimize slow operations

### New Features
- **Multi-platform support**: YouTube, Facebook Gaming, etc.
- **Cloud storage**: S3, Google Drive integration
- **Mobile apps**: React Native or Flutter
- **Analytics**: Recording statistics and insights

### Infrastructure
- **CI/CD**: Improve GitHub Actions workflows
- **Docker**: Optimize container images
- **Monitoring**: Add health checks and metrics
- **Security**: Security audits and improvements

## Getting Help

If you need help contributing:

1. **Check existing documentation** first
2. **Search existing issues** for similar questions
3. **Create a new issue** with the `question` label
4. **Join discussions** in GitHub Discussions

## Recognition

Contributors will be recognized in:
- `README.md` contributors section
- Release notes for significant contributions
- GitHub contributors page

Thank you for contributing to StreamVault!
