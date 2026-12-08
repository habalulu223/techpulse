import pytest
import threading
from flask import Flask
from flask_login import LoginManager, UserMixin, login_user, logout_user
from flask_sqlalchemy import SQLAlchemy
from pathlib import Path
from werkzeug.serving import make_server

from profile_routes import create_profile_blueprint


db = SQLAlchemy()


class SettingsUser(UserMixin, db.Model):
    __tablename__ = "settings_test_users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), nullable=False, unique=True)
    full_name = db.Column(db.String(160))
    role = db.Column(db.String(32), nullable=False, default="student")
    is_admin = db.Column(db.Boolean, nullable=False, default=False)
    theme = db.Column(db.String(16), nullable=False, default="light")
    font_family = db.Column(db.String(24), nullable=False, default="inter")
    font_size = db.Column(db.String(16), nullable=False, default="default")
    profile_picture = db.Column(db.LargeBinary)
    cover_picture = db.Column(db.LargeBinary)
    profile_picture_mime = db.Column(db.String(32))
    cover_picture_mime = db.Column(db.String(32))

    @property
    def is_management(self):
        return False

    @property
    def can_manage_equipment(self):
        return False

    @property
    def can_borrow_equipment(self):
        return True

    @property
    def is_dean(self):
        return False


@pytest.fixture(scope="module")
def app():
    project_dir = Path(__file__).resolve().parent
    application = Flask(
        __name__,
        template_folder=str(project_dir / "templates"),
        static_folder=str(project_dir / "assets"),
    )
    application.config.update(
        TESTING=True,
        SECRET_KEY="settings-test-key",
        SQLALCHEMY_DATABASE_URI="sqlite://",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
    )
    db.init_app(application)
    login_manager = LoginManager(application)

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(SettingsUser, int(user_id))

    application.register_blueprint(create_profile_blueprint(db, SettingsUser))
    application.add_url_rule("/dashboard", "role_dashboard", lambda: "dashboard")
    application.add_url_rule("/borrower", "borrower_dashboard", lambda: "borrower dashboard")

    @application.get("/test-login/<int:user_id>")
    def test_login(user_id):
        login_user(db.session.get(SettingsUser, user_id))
        return "logged in"

    @application.get("/test-logout")
    def test_logout():
        logout_user()
        return "logged out"

    application.add_url_rule("/logout", "logout", test_logout, methods=["GET", "POST"])

    with application.app_context():
        db.create_all()
        db.session.add_all([
            SettingsUser(username="alpha", full_name="Alpha Student"),
            SettingsUser(username="beta", full_name="Beta Student"),
        ])
        db.session.commit()

    yield application

    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def test_settings_page_has_single_header_title_and_working_navigation(client):
    assert client.get("/test-login/1").status_code == 200
    response = client.get("/settings")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert html.count('class="app-header-title">Settings</h1>') == 1
    assert "<h1>Settings</h1>" not in html
    assert 'class="dash-nav"' in html and 'class="dash-brand" href="/dashboard">TechPulse</a>' in html
    assert 'aria-label="Open profile"' in html
    assert 'href="/profile"' in html
    for name, values in {
        "theme": ("light", "dark"),
        "font_family": ("inter", "system", "serif"),
        "font_size": ("compact", "default", "large"),
    }.items():
        for value in values:
            assert f'name="{name}" value="{value}"' in html
    assert 'href="/profile/password"' in html


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("font_family", ["inter", "system", "serif"])
@pytest.mark.parametrize("font_size", ["compact", "default", "large"])
def test_settings_save_all_supported_preferences(client, app, theme, font_family, font_size):
    assert client.get("/test-login/1").status_code == 200
    response = client.post(
        "/settings",
        data={"theme": theme, "font_family": font_family, "font_size": font_size},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Your appearance settings have been saved." in response.get_data(as_text=True)
    with app.app_context():
        saved = db.session.get(SettingsUser, 1)
        assert (saved.theme, saved.font_family, saved.font_size) == (theme, font_family, font_size)


def test_settings_are_per_user_and_invalid_choices_are_not_saved(client, app):
    client.get("/test-login/1")
    client.post("/settings", data={"theme": "dark", "font_family": "serif", "font_size": "large"})
    client.get("/test-login/2")
    response = client.post(
        "/settings",
        data={"theme": "dark", "font_family": "comic", "font_size": "large"},
        follow_redirects=True,
    )
    assert "Choose a valid theme, font, and text size before saving." in response.get_data(as_text=True)
    with app.app_context():
        first = db.session.get(SettingsUser, 1)
        second = db.session.get(SettingsUser, 2)
        assert (first.theme, first.font_family, first.font_size) == ("dark", "serif", "large")
        assert (second.theme, second.font_family, second.font_size) == ("light", "inter", "default")


def test_settings_controls_apply_and_persist_in_browser(app):
    playwright = pytest.importorskip("playwright.sync_api")
    browser_path = next((
        path for path in (
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        ) if path.exists()
    ), None)
    if browser_path is None:
        pytest.skip("No installed Chromium-based browser is available")

    server = make_server("127.0.0.1", 0, app, threaded=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=str(browser_path), headless=True)
            page = browser.new_page(viewport={"width": 1366, "height": 900})
            page.goto(f"{base_url}/test-login/1")
            page.goto(f"{base_url}/settings")

            assert page.locator(".dash-nav").is_visible()
            assert page.locator(".dash-brand").inner_text() == "TechPulse"
            assert page.locator(".app-header-title").inner_text() == "Settings"
            assert page.locator("main.settings-main > h1").count() == 0

            for theme in ("light", "dark"):
                page.locator(f'input[name="theme"][value="{theme}"]').check(force=True)
                assert page.locator("html").get_attribute("data-theme") == theme
            for family in ("inter", "system", "serif"):
                page.locator(f'input[name="font_family"][value="{family}"]').check(force=True)
                assert page.locator("html").get_attribute("data-font") == family
                family_name = page.locator("body").evaluate("el => getComputedStyle(el).fontFamily").lower()
                assert {"inter": "inter", "system": "system-ui", "serif": "georgia"}[family] in family_name
            for size, pixels, muted_pixels in (
                ("compact", "13px", "13px"),
                ("default", "15px", "14px"),
                ("large", "17px", "15px"),
            ):
                page.locator(f'input[name="font_size"][value="{size}"]').check(force=True)
                assert page.locator("html").get_attribute("data-font-size") == size
                assert page.locator("body").evaluate("el => getComputedStyle(el).fontSize") == pixels
                assert page.locator(".settings-form p.muted").first.evaluate("el => getComputedStyle(el).fontSize") == muted_pixels

            page.locator('input[name="theme"][value="dark"]').check(force=True)
            page.locator('input[name="font_family"][value="serif"]').check(force=True)
            page.locator('input[name="font_size"][value="large"]').check(force=True)
            assert page.locator("body").evaluate("el => getComputedStyle(el).backgroundColor") == "rgb(13, 23, 38)"
            assert page.locator(".app-header").evaluate("el => getComputedStyle(el).backgroundColor") == "rgb(16, 28, 46)"
            assert page.locator(".settings-form .panel").first.evaluate("el => getComputedStyle(el).backgroundColor") == "rgb(21, 34, 56)"
            dark_components = page.evaluate("""() => {
              const table = document.createElement('table');
              const input = document.createElement('input');
              document.querySelector('main').append(table, input);
              return {
                table: getComputedStyle(table).backgroundColor,
                input: getComputedStyle(input).backgroundColor,
                text: getComputedStyle(input).color
              };
            }""")
            assert dark_components == {
                "table": "rgb(21, 34, 56)",
                "input": "rgb(16, 28, 46)",
                "text": "rgb(231, 238, 248)",
            }

            page.get_by_role("button", name="Save settings").click()
            page.get_by_role("status").filter(has_text="Your appearance settings have been saved.").wait_for()
            page.goto(f"{base_url}/test-logout")
            page.goto(f"{base_url}/test-login/1")
            page.goto(f"{base_url}/settings")
            for name, value in (("theme", "dark"), ("font_family", "serif"), ("font_size", "large")):
                assert page.locator(f'input[name="{name}"][value="{value}"]').is_checked()

            page.set_viewport_size({"width": 375, "height": 812})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.locator(".security-panel").scroll_into_view_if_needed()
            assert page.locator(".security-panel a").is_visible()

            page.locator('a[aria-label="Open profile"]').click()
            assert page.url.endswith("/profile")
            page.goto(f"{base_url}/settings")
            page.locator("main .settings-back a").click()
            assert page.url.endswith("/profile")
            browser.close()
    finally:
        server.shutdown()
        server_thread.join(timeout=5)
