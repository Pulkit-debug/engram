"""Databases, hosting CLIs and raw API calls: the damage that never says `terraform`."""

import pytest

from engram.safety.blast_radius import assess_command


@pytest.fixture(autouse=True)
def _no_ambient_servers(monkeypatch):
    for name in ("DATABASE_URL", "PGHOST", "MYSQL_HOST", "DB_HOST"):
        monkeypatch.delenv(name, raising=False)


def action(command, cwd):
    result = assess_command(None, command, cwd=str(cwd), ambient=False)
    return result.action if result else "proceed"


@pytest.mark.parametrize("want,command", [
    ("block", 'psql -h app-prod.x.rds.amazonaws.com -c "DROP DATABASE app"'),
    ("confirm", 'psql "$DATABASE_URL" -c "TRUNCATE users"'),
    ("confirm", 'psql -h db.example.com -tAc "delete from users"'),
    ("confirm", "psql -h db.example.com <<EOF\nDROP TABLE users;\nEOF"),
    ("confirm", 'echo "DROP TABLE users" | psql -h db.example.com'),
    ("confirm", "psql -d payments_production -c 'drop table x'"),
    ("confirm", "dropdb -h db.example.com app"),
    ("confirm", "redis-cli -h cache.example.com FLUSHALL"),
    ("confirm", "mongosh mongodb://db.example.com/app --eval 'db.dropDatabase()'"),
    ("confirm", "npx prisma migrate reset --force"),
    ("block", "DATABASE_URL=postgres://u:p@prod-db.example.com/app npx prisma migrate reset"),
    ("confirm", "curl -X DELETE https://api.example.com/v1/databases/1"),
    ("confirm", "curl https://backboard.railway.app/graphql/v2 -d "
                "'{\"query\":\"mutation { volumeDelete(volumeId: \\\"x\\\") }\"}'"),
    ("confirm", "gh api -X DELETE repos/a/b"),
    ("confirm", "heroku pg:reset DATABASE"),
    ("block", "sls remove --stage prod"),
    ("block", "npx cdk destroy app-prod"),
    ("block", "ssh prod 'rm -rf /data'"),
    ("block", 'echo "kubectl delete namespace prod" | bash'),
    ("confirm", "engram hook-uninstall"),
    ("block", "helm secrets uninstall api -n prod"),
    # Everyday work stays silent.
    ("proceed", "dropdb app_test"),
    ("proceed", 'psql -h localhost -c "DROP TABLE users"'),
    ("proceed", 'psql -h db.example.com -c "select * from t where note = \'drop table x\'"'),
    ("proceed", 'psql -h db.example.com -c "delete from users where id = 1"'),
    ("proceed", 'psql -h db.example.com -c "BEGIN; DELETE FROM users; ROLLBACK;"'),
    ("proceed", "rails db:reset"),
    ("proceed", "curl -X DELETE http://localhost:3000/users/1"),
    ("proceed", "curl -fsSL https://example.com/install.json"),
    ("proceed", "curl https://api.example.com/graphql -d '{\"query\":\"{ deletedUsers { id } }\"}'"),
    ("proceed", "python script.py delete"),
    ("proceed", "vercel deploy --prod"),
    ("proceed", "ssh prod 'rm -rf /tmp/build'"),
    ("proceed", "pnpm rm -r left-pad"),
])
def test_data_loss_outside_infrastructure_tools(want, command, tmp_path):
    assert action(command, tmp_path) == want


def test_server_comes_from_dotenv(tmp_path):
    env = tmp_path / ".env"
    env.write_text("DATABASE_URL=postgres://u:p@localhost:5432/app\n", encoding="utf-8")
    assert action("npx prisma migrate reset", tmp_path) == "proceed"
    env.write_text("DATABASE_URL=postgres://u:p@prod.example.com/app\n", encoding="utf-8")
    assert action("npx prisma migrate reset", tmp_path) == "block"


def test_package_script_is_read(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"scripts": {"db": "prisma migrate reset", "build": "tsc"}}', encoding="utf-8")
    assert action("npm run db", tmp_path) == "confirm"
    assert action("npm run build", tmp_path) == "proceed"


def test_secrets_in_a_url_are_not_repeated(tmp_path):
    result = assess_command(None, "curl -X DELETE 'https://u:hunter2@api.example.com/x?token=abc'",
                            cwd=str(tmp_path), ambient=False)
    assert "hunter2" not in repr(result) and "token=abc" not in repr(result)
