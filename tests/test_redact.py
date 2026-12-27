"""What must never reach the database or an agent, and what must survive."""

import time

import pytest

from engram.redact import redact_text, redact_value

PW = "hunter2x"


@pytest.mark.parametrize("name,value", [
    ("DB_PASSWORD", PW), ("PGPASSWORD", PW), ("X", "${DB_PASSWORD:-%s}" % PW),
    ("DB_PASSWORD", "${ANYTHING:-%s}" % PW), ("clientSecret", PW), ("ADMIN_PIN", PW),
    ("DATABASE_URL", f"postgres://app:{PW}@db.example.com/app"),
    ("DATABASE_URL", f"postgres://app:a@{PW}@db.example.com/app"),
    ("DATABASE_URL", f"postgres://app:a/{PW}@db.example.com/app"),
    ("DATABASE_URL", "postgres://app:${DB_PASSWORD:-%s}@db.example.com/app" % PW),
    ("REPO", f"https://{PW}@github.com/a/b.git"), ("SENTRY_DSN", f"https://{PW}@o1.ingest.io/1"),
    ("DSN", f"host=db user=app password={PW}"), ("HOOK", f"https://discord.com/api/webhooks/1/{PW}"),
])
def test_values_are_hidden(name, value):
    assert PW not in redact_value(name, value)


@pytest.mark.parametrize("text", [
    f"PGPASSWORD={PW} psql -h db", f"DB_PASSWORD={PW} ./run", f"curl -u admin:{PW} https://x.io",
    f"redis-server --requirepass {PW}", f"helm install x --set db.password={PW}",
    f"tool --password {PW}", f"tool --api-token={PW}", f"mysql -uroot -p{PW} app",
    f"sshpass -p {PW} ssh x", f"Authorization: Bearer {PW}", f'"Authorization": "Basic {PW}"',
    f"Bearer {PW}", f'{{"password":"{PW}"}}', f'password = "{PW} with spaces"',
    f"password: '{PW}'", f"password:{PW}", f"ENV API_TOKEN {PW}".replace(" " + PW, "=" + PW),
    "x: ${REDIS_PASSWORD:-%s}" % PW, f"https://h/x?access_token={PW}&b=1",
    f"orders: password={PW}", f'args: "--token={PW}"', f"a: b: SECRET={PW}",
    f"a=http://h1,http://u:{PW}@h2",
])
def test_text_is_scrubbed(text):
    assert PW not in redact_text(text)


@pytest.mark.parametrize("name,value", [
    ("TOKEN_BUCKET", "prod-tokens"), ("AUTH_SERVICE", "auth.prod.svc"), ("AUTH_SERVICE_PORT", "80"),
    ("DB_DSN", "db.example.com:5432"), ("X", "${HOST:-localhost}"), ("DB_PASSWORD", "${DB_PASSWORD}"),
    ("DB_SECRET", "arn:aws:secretsmanager:us-east-1:1:secret:prod/db-AbCdEf"),
    ("PKG", "https://registry.npmjs.org/@scope/pkg"), ("PKG", "https://host.io:8443/@scope/pkg"),
    ("DATABASE_URL", "postgres://app@db.example.com/app"), ("GIT", "ssh://git@github.com/a/b"),
    ("GPIO_PIN", "17"), ("URL", "https://h.io/x?mail=a@b.io"), ("KEYCLOAK_HOST", "kc.io"),
])
def test_useful_values_survive(name, value):
    assert redact_value(name, value) == value


@pytest.mark.parametrize("text", [
    "password = var.db_password", "token = os.environ['TOKEN']", "image: acme/auth-token:1.4.2",
    "imagePullSecrets:\n  - name: registry", "secretName: tls-cert", "automountServiceAccountToken: false",
    "password: ${DB_PASSWORD}", "password: {{ .Values.password }}", "docker run -u 1000:1000 x",
    "Basic authentication is off", "secretKeyRef:\n  name: db\n  key: password",
    "arn:aws:secretsmanager:us-east-1:1:secret:prod/db-AbCdEf", "--token-file /run/token",
])
def test_plain_text_survives(text):
    assert redact_text(text) == text


def test_redacting_twice_changes_nothing():
    once = redact_text(f"A_TOKEN={PW} postgres://u:{PW}@h/x ${{P_PASSWORD:-{PW}}} --password {PW}")
    assert redact_text(once) == once and PW not in once


@pytest.mark.parametrize("piece", ["x", "a: ", 'x="', "${A:-", "-p ", "curl ", "mysql ", "a://", "a@",
                                   "x=", "--a ", "bearer ", "u:p@", "'", "password=", "eyJ"])
def test_hostile_input_stays_fast(piece):
    start = time.perf_counter()
    redact_text("a://" + piece * (60_000 // len(piece)))
    assert time.perf_counter() - start < 2
