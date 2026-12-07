"""99acres refuses plain requests (403) before any login. Connecting makes one plain GET of the login page; a refusal
marks it blocked. Never add a way around it. Listings stay import-only."""
from flats.connectors import refusing_site

NAME = "acres99"
start_login, continue_login, check, reveal = refusing_site(NAME, "https://www.99acres.com/login", "99acres")
