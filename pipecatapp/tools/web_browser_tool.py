import base64
import sys
import urllib.parse
import ipaddress
import socket
import asyncio
import logging
from unittest.mock import MagicMock

# Mock playwright if it's not available
try:
    from playwright.async_api import async_playwright, Playwright, Browser, Page
except ImportError:
    sys.modules['playwright'] = MagicMock()
    sys.modules['playwright.async_api'] = MagicMock()
    async_playwright = MagicMock()
    Playwright = MagicMock()
    Browser = MagicMock()
    Page = MagicMock()

# Import shared security validation
try:
    from pipecatapp.net_utils import validate_url
except ImportError:
    # Attempt relative import if package resolution fails
    try:
        from ..net_utils import validate_url
    except ImportError:
         # Fallback logic if imports fail (e.g. standalone test)
         logging.warning("Could not import validate_url from net_utils. Using local fallback.")
         async def validate_url(url: str) -> str:
            try:
                parsed = urllib.parse.urlparse(url)
            except Exception:
                raise ValueError("Invalid URL format.")

            if parsed.scheme not in ('http', 'https'):
                raise ValueError(f"Blocked: Scheme '{parsed.scheme}' is not allowed. Only http/https.")

            hostname = parsed.hostname
            if not hostname:
                 raise ValueError("Blocked: Invalid hostname.")

            if hostname.lower() in ('localhost', '127.0.0.1', '::1', '0.0.0.0'):
                 raise ValueError(f"Blocked: Access to {hostname} is forbidden.")

            try:
                loop = asyncio.get_running_loop()
                addr_info = await loop.run_in_executor(None, socket.getaddrinfo, hostname, None)
                ips = set(res[4][0] for res in addr_info)
            except socket.gaierror:
                 raise ValueError(f"Blocked: Could not resolve hostname {hostname}.")

            for ip_str in ips:
                 try:
                    ip = ipaddress.ip_address(ip_str)
                 except ValueError:
                     continue
                 if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
                    raise ValueError(f"Blocked: Host {hostname} resolves to restricted IP {ip_str}.")

            # Fallback returns original URL (DNS rebinding protection limited in fallback mode)
            return url

class WebBrowserTool:
    """A tool for browsing the web to answer questions and interact with sites.

    This class wraps the Playwright library to provide the agent with a
    fully-featured web browser that it can control programmatically. It can
    navigate, read content, and interact with web elements.

    Attributes:
        description (str): A brief description of the tool's purpose.
        name (str): The name of the tool.
        playwright: The Playwright instance.
        browser: The browser instance (Chromium).
        page: The currently active browser page.
    """
    def __init__(self):
        """Initializes the WebBrowserTool attributes.

        Note: Playwright is initialized lazily or via ensure_initialized to support async contexts.
        """
        self.description = "A tool for browsing the web to answer questions."
        self.name = "web_browser"
        self.playwright: Playwright = None
        self.browser: Browser = None
        self.page: Page = None


    def get_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": getattr(self, "name", "webbrowsertool"),
                "description": getattr(self, "description", "Tool WebBrowserTool"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "description": "The action to perform. Available: ensure_initialized, goto, get_page_content, get_screenshot, click, type, click_at, type_text_at, close"
                        },
                        "kwargs": {
                            "type": "object",
                            "description": "Additional arguments for the action."
                        }
                    },
                    "required": ["action"]
                }
            }
        }

    def execute(self, action: str, **kwargs):
        if action == "ensure_initialized":
            return getattr(self, "ensure_initialized")(**kwargs.get("kwargs", kwargs))
        if action == "goto":
            return getattr(self, "goto")(**kwargs.get("kwargs", kwargs))
        if action == "get_page_content":
            return getattr(self, "get_page_content")(**kwargs.get("kwargs", kwargs))
        if action == "get_screenshot":
            return getattr(self, "get_screenshot")(**kwargs.get("kwargs", kwargs))
        if action == "click":
            return getattr(self, "click")(**kwargs.get("kwargs", kwargs))
        if action == "type":
            return getattr(self, "type")(**kwargs.get("kwargs", kwargs))
        if action == "click_at":
            return getattr(self, "click_at")(**kwargs.get("kwargs", kwargs))
        if action == "type_text_at":
            return getattr(self, "type_text_at")(**kwargs.get("kwargs", kwargs))
        if action == "close":
            return getattr(self, "close")(**kwargs.get("kwargs", kwargs))
        else:
            return f"Unknown action: {action}"

    async def ensure_initialized(self):
        """Ensures Playwright, Browser, and Page are initialized."""
        import os
        if not self.playwright:
            self.playwright = await async_playwright().start()
        if not self.browser:
            # Connect to a remote browser runner using CDP
            # Default to consul service discovery domain or cluster IP if available
            remote_browser_url = os.getenv("PLAYWRIGHT_REMOTE_URL", "ws://browser-runner.service.consul:9222")
            try:
                self.browser = await self.playwright.chromium.connect_over_cdp(remote_browser_url)
            except Exception as e:
                logging.error(f"Failed to connect to remote browser at {remote_browser_url}: {e}")
                # Fallback to local launch if possible (e.g. testing)
                self.browser = await self.playwright.chromium.launch()
        if not self.page:
            self.page = await self.browser.new_page()

    async def goto(self, url: str) -> str:
        """Navigates the browser to a specific URL.

        Args:
            url (str): The URL to navigate to.

        Returns:
            str: A confirmation message on success, or an error message.
        """
        try:
            # Security Check: Validate URL before navigation
            # Returns the original URL if safe (or allowlisted) to support Virtual Hosts.
            # Note: DNS rebinding protection is limited here to favor functionality.
            safe_url = await validate_url(url)

            await self.ensure_initialized()
            await self.page.goto(safe_url)
            return f"Successfully navigated to {url}."
        except ValueError as ve:
            return f"Security Error: {ve}"
        except Exception as e:
            return f"Error navigating to {url}: {e}"

    async def get_page_content(self) -> str:
        """Returns the full HTML content of the current page.

        Returns:
            str: The page's HTML content, or an error message.
        """
        try:
            await self.ensure_initialized()
            return await self.page.content()
        except Exception as e:
            return f"Error getting page content: {e}"

    async def get_screenshot(self) -> str:
        """Takes a screenshot of the current page and returns it as a base64 string.

        Returns:
            str: A base64-encoded string of the screenshot PNG, or an error message.
        """
        try:
            await self.ensure_initialized()
            screenshot_bytes = await self.page.screenshot()
            return base64.b64encode(screenshot_bytes).decode('utf-8')
        except Exception as e:
            return f"Error taking screenshot: {e}"

    async def click(self, selector: str) -> str:
        """Clicks on an element on the page, identified by a CSS selector.

        Args:
            selector (str): The CSS selector of the element to click.

        Returns:
            str: A confirmation message on success, or an error message.
        """
        try:
            await self.ensure_initialized()
            await self.page.click(selector)
            return f"Successfully clicked on element with selector '{selector}'."
        except Exception as e:
            return f"Error clicking on element with selector '{selector}': {e}"

    async def type(self, selector: str, text: str) -> str:
        """Types text into an input field, identified by a CSS selector.

        Args:
            selector (str): The CSS selector of the input element.
            text (str): The text to type into the element.

        Returns:
            str: A confirmation message on success, or an error message.
        """
        try:
            await self.ensure_initialized()
            await self.page.type(selector, text)
            return f"Successfully typed '{text}' into element with selector '{selector}'."
        except Exception as e:
            return f"Error typing into element with selector '{selector}': {e}"

    async def click_at(self, x: int, y: int) -> str:
        """Clicks the mouse at a specific (x, y) coordinate on the page.

        Args:
            x (int): The x-coordinate to click.
            y (int): The y-coordinate to click.

        Returns:
            str: A confirmation message on success, or an error message.
        """
        try:
            await self.ensure_initialized()
            await self.page.mouse.click(x, y)
            return f"Successfully clicked at ({x}, {y})."
        except Exception as e:
            return f"Error clicking at ({x}, {y}): {e}"

    async def type_text_at(self, x: int, y: int, text: str) -> str:
        """Clicks at a coordinate and then types text.

        Args:
            x (int): The x-coordinate to click.
            y (int): The y-coordinate to click.
            text (str): The text to type.

        Returns:
            str: A confirmation message on success, or an error message.
        """
        try:
            await self.ensure_initialized()
            await self.page.mouse.click(x, y)
            await self.page.keyboard.type(text)
            return f"Successfully typed '{text}' at ({x}, {y})."
        except Exception as e:
            return f"Error typing at ({x}, {y}): {e}"

    async def close(self):
        """Closes the browser and stops the Playwright instance."""
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()
