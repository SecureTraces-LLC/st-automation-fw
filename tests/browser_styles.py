"""Check the dashboard and report's shared text and font-loading rules in Chromium."""

from playwright.sync_api import Page

_SYSTEM_FONT = 'system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif'
_MONO_FONT = 'ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace'


def assert_readable_text(page: Page) -> None:
    styles = page.evaluate(
        r"""async ({system, mono}) => {
            await document.fonts.ready;
            const normalize = value => value.replace(/["']/g, "").split(",").map(s => s.trim());
            const errors = [];
            const textElements = new Set(
                document.querySelectorAll("button, input, select, textarea"),
            );
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            for (let node = walker.nextNode(); node; node = walker.nextNode()) {
                if (node.textContent.trim()) textElements.add(node.parentElement);
            }
            for (const element of textElements) {
                const {width, height} = element.getBoundingClientRect();
                const style = getComputedStyle(element);
                if (!width || !height || style.visibility !== "visible") continue;

                const expected = element.closest(".sta-mono, code, pre, kbd, samp") ? mono : system;
                const family = normalize(style.fontFamily).join(",");
                if (parseFloat(style.fontSize) < 14 || family !== normalize(expected).join(",")) {
                    const label = element.textContent.trim().slice(0, 80) || element.tagName;
                    errors.push([label, style.fontSize, style.fontFamily]);
                }
            }
            return {
                bodySize: getComputedStyle(document.body).fontSize,
                textErrors: errors,
                loadedFonts: Array.from(document.fonts)
                    .filter(font => font.status === "loaded")
                    .map(font => font.family),
                fontRequests: performance.getEntriesByType("resource")
                    .map(entry => entry.name)
                    .filter(name => /\.(woff2?|ttf|otf|eot)(?:[?#]|$)/i.test(name)),
            };
        }""",
        {"system": _SYSTEM_FONT, "mono": _MONO_FONT},
    )
    assert styles == {
        "bodySize": "16px",
        "textErrors": [],
        "loadedFonts": [],
        "fontRequests": [],
    }, styles
