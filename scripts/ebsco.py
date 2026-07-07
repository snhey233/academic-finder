"""EBSCOhost — VPN 搜索 + 全文下载（弹框下载 + API响应拦截）

通过 Playwright CDP 连接已打开的 Chrome，经学校 WebVPN 访问 EBSCOhost。
下载方式（已验证可行）：
  1. 搜索文章 → 进入详情页
  2. 点击 value="download" 按钮 → 弹出格式选择框（PDF默认选中）
  3. 点击 data-auto="bulk-download-modal-download-button" 确认下载
  4. 拦截 /api/search/v1/record/{id}/fulltext/pdf 响应 → 直接保存 PDF 文件

用法:
  python main.py ebsco "keyword | startYear endYear | count | outputDir | vpnDomain"
"""

import os
import re
import json
import base64
import asyncio
import urllib.parse
from datetime import datetime, timezone

from utils import sp, log, safe_filename, ensure_output_dir, FailedRecord, get_vpn_domain, connect_playwright_async_with_timeout, check_chrome_cdp, validate_pdf


DEFAULT_COUNT = 10
DEFAULT_OUTPUT = "./EBSCO_Results"
EBSCO_PROFILE_ID = os.environ.get("EBSCO_PROFILE_ID", "")


def parse_args(args_text: str) -> dict:
    params = {
        "keyword": "",
        "start_year": 2016,
        "end_year": 2026,
        "count": DEFAULT_COUNT,
        "output_dir": DEFAULT_OUTPUT,
        "vpn_domain": "",
        "journal": "",
    }
    if not args_text or not args_text.strip():
        return params
    parts = [p.strip() for p in args_text.split("|")]
    if len(parts) >= 1 and parts[0]:
        params["keyword"] = parts[0]
    if len(parts) >= 2 and parts[1]:
        years = parts[1].split()
        if len(years) >= 1 and years[0].isdigit():
            params["start_year"] = int(years[0])
        if len(years) >= 2 and years[1].isdigit():
            params["end_year"] = int(years[1])
    if len(parts) >= 3 and parts[2].isdigit():
        params["count"] = int(parts[2])
    if len(parts) >= 4 and parts[3]:
        params["output_dir"] = parts[3]
    # Collect key=value params from ALL remaining segments (including early positions)
    key_value_params = {}
    for raw in parts[4:]:
        if "=" not in raw:
            continue
        key, _, value = raw.partition("=")
        key = key.strip().lower().replace("-", "_")
        value = value.strip()
        if key and value:
            key_value_params[key] = value
    # Assign known key=value params; only the first non-key=value segment is vpn_domain
    known_keys = {"journal", "vpn_domain"}
    if len(parts) >= 5 and parts[4]:
        if "=" in parts[4]:
            for k, v in key_value_params.items():
                if k in known_keys:
                    params[k] = v
        else:
            params["vpn_domain"] = parts[4]
    # Merge remaining known key=value params not already set
    for k, v in key_value_params.items():
        if k in known_keys and not params.get(k):
            params[k] = v
    return params


def _extract_profile_id(url: str) -> str:
    """从 EBSCO URL 中提取 profile ID，如 /c/dmjzjj/ -> dmjzjj"""
    m = re.search(r'/c/([a-z0-9_]+)/', url)
    if m:
        return m.group(1)
    m = re.search(r'cust_id\s*[:=]\s*["\']?([a-z0-9_]+)', url)
    if m:
        return m.group(1)
    return ""


def _detect_vpn_domain_and_profile(page, given_domain="", given_profile=""):
    """从当前已打开的页面中自动检测 VPN 域名和 EBSCO profile ID。

    优先查找已打开的 EBSCO 页面（含 VPN 前缀），从中提取信息。
    返回 (vpn_domain, profile_id, ebsco_domain)。
    """
    result_vpn = given_domain
    result_profile = given_profile
    found_ebsco_url = ""

    try:
        ctx = page.context
        for pg in ctx.pages:
            url = pg.url.lower()
            # 查找 EBSCO 页面（含 VPN 代理前缀或原生域名）
            if "ebsco" in url and "search.ebscohost" not in url:
                found_ebsco_url = pg.url
                parsed = urllib.parse.urlparse(pg.url)
                hostname = parsed.hostname or ""

                # 提取 VPN 域名后缀
                if "webvpn." in hostname or ".vpn." in hostname:
                    dot_parts = hostname.split(".")
                    if len(dot_parts) > 2:
                        # research-ebsco-com-443.webvpn.upc.edu.cn -> webvpn.upc.edu.cn
                        vpn_match = re.search(r'\.(webvpn\..+)$', hostname)
                        if not vpn_match:
                            vpn_match = re.search(r'\.(vpn\..+)$', hostname)
                        if vpn_match:
                            result_vpn = vpn_match.group(1)
                    log("EBSCO", f"Detected VPN domain from EBSCO tab: {result_vpn}")
                else:
                    log("EBSCO", f"EBSCO tab found (no VPN prefix): {hostname}")

                # 提取 profile ID
                pid = _extract_profile_id(pg.url)
                if pid:
                    result_profile = pid
                    log("EBSCO", f"Detected profile ID from EBSCO tab: {pid}")
                break  # 用找到的第一个 EBSCO 页面
    except Exception as e:
        log("EBSCO", f"Tab detection error: {e}")

    # 如果还没有 VPN domain，尝试从任意 VPN 页面获取
    if not result_vpn:
        try:
            ctx = page.context
            for pg in ctx.pages:
                url = pg.url.lower()
                if "webvpn." in url or ".vpn." in url:
                    parsed = urllib.parse.urlparse(pg.url)
                    hostname = parsed.hostname or ""
                    vpn_match = re.search(r'\.(webvpn\..+)$', hostname)
                    if not vpn_match:
                        vpn_match = re.search(r'\.(vpn\..+)$', hostname)
                    if vpn_match:
                        result_vpn = vpn_match.group(1)
                        log("EBSCO", f"Detected VPN domain (any tab): {result_vpn}")
                    else:
                        result_vpn = hostname
                        log("EBSCO", f"Detected VPN domain (any tab, full): {result_vpn}")
                    break
        except Exception:
            pass

    # Fallback
    if not result_vpn:
        result_vpn = get_vpn_domain("webvpn.upc.edu.cn")
        log("EBSCO", f"Using default VPN domain: {result_vpn}")

    # 构建 EBSCO 代理域名
    if result_vpn:
        # 尝试多种常见代理前缀模式
        candidates = [
            f"research-ebsco-com-443.{result_vpn}",
            f"ebscohost-com-443.{result_vpn}",
            f"search-ebscohost-com.{result_vpn}",
        ]
        ebsco_domain = candidates[0]
        log("EBSCO", f"EBSCO proxy domain: {ebsco_domain}")
    else:
        ebsco_domain = "search.ebscohost.com"
        log("EBSCO", "No VPN domain, falling back to search.ebscohost.com")

    return result_vpn, result_profile, ebsco_domain, found_ebsco_url


async def _get_article_title(page, rec_id: str) -> str:
    """从详情页提取论文标题"""
    try:
        title = await page.evaluate("""() => {
            const els = document.querySelectorAll('h1, .article-title, [class*=title]');
            for (const el of els) {
                const t = (el.textContent || '').trim();
                if (t.length > 10) return t;
            }
            return '';
        }""")
        return title or f"article_{rec_id}"
    except Exception:
        return f"article_{rec_id}"


async def main_async(args_text: str):
    """Async main workflow using Playwright."""
    params = parse_args(args_text)
    keyword = params["keyword"]
    if not keyword:
        log("EBSCO", "Keyword is required.")
        print("Enter search keyword (e.g. FinTech): ", end="")
        keyword = input().strip()
        if not keyword:
            log("EBSCO", "No keyword provided, exiting.")
            return
        params["keyword"] = keyword

    output_dir = ensure_output_dir(params["output_dir"])
    year_range = f"{params['start_year']}-{params['end_year']}"
    log("EBSCO", f"Keyword: {params['keyword']}")
    log("EBSCO", f"Year: {year_range} | Count: {params['count']} | Output: {output_dir}")
    log("EBSCO", f"VPN domain: {params['vpn_domain'] or '(auto-detect)'}")

    ok, info = check_chrome_cdp()
    if not ok:
        log("EBSCO", f"ERROR: Chrome CDP not available: {info}")
        log("EBSCO", "Run 'python scripts/chrome.py' first, or start Chrome with --remote-debugging-port=9222")
        return

    p, browser = None, None
    log("EBSCO", "Connecting to Chrome...")
    try:
        p, browser, page = await connect_playwright_async_with_timeout(timeout=30000)
    except Exception as e:
        log("EBSCO", f"Cannot connect to Chrome: {e}")
        log("EBSCO", 'Ensure Chrome running with: --remote-debugging-port=9222 --remote-allow-origins=*')
        return

    try:
        # ===== 自动检测：优先从已有 EBSCO 页面提取信息 =====
        vpn_domain, profile_id, ebsco_domain, existing_ebsco_url = \
            _detect_vpn_domain_and_profile(page, params["vpn_domain"], EBSCO_PROFILE_ID)

        if profile_id:
            sp(f"[EBSCO] Using profile ID: {profile_id}")
        else:
            sp("[EBSCO] WARNING: No EBSCO profile ID detected. Search may fail.")
            sp("[EBSCO] Please open EBSCO through your school VPN in Chrome first.")

        if existing_ebsco_url:
            log("EBSCO", f"Found existing EBSCO page, using as base")
            # 如果已有 EBSCO 页面，直接用它
            try:
                await page.goto(existing_ebsco_url, wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(3000)
            except Exception:
                pass

        # ===== 构建搜索 URL =====
        if profile_id and ebsco_domain:
            search_url = f"https://{ebsco_domain}/c/{profile_id}/search/advanced/filters"
        elif ebsco_domain and ebsco_domain != "search.ebscohost.com":
            search_url = f"https://{ebsco_domain}/c/search/advanced/filters"
        else:
            search_url = "https://search.ebscohost.com/login.aspx?authtype=shib&group=CHINA+CERNET+Federation"

        log("EBSCO", f"Navigating to: {search_url[:90]}...")
        try:
            await page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(5000)
        except Exception as e:
            log("EBSCO", f"Navigation failed: {e}")
            # 如果导航失败，提示用户手动操作
            log("EBSCO", "Please manually navigate to EBSCO search page in Chrome")
            input("Press Enter after you're on the EBSCO search page...")

        # ===== 登录检测 =====
        current_url = page.url.lower()
        log("EBSCO", f"Current URL: {current_url[:100]}...")

        # 检测是否需要登录
        need_login = await page.evaluate("""() => {
            const body = document.body?.textContent?.toLowerCase() || '';
            return body.includes('sign in') && body.includes('password')
                   && !body.includes('search') ? 'yes' : 'no';
        }""")
        if need_login == 'yes':
            log("EBSCO", "Login page detected. Please log in manually.")
            sp("[EBSCO] Please log in with your institutional account in Chrome")
            input("Press Enter after login is complete...")
            await page.wait_for_timeout(3000)

        # 如果前面还没获取到 profile_id，尝试从当前 URL 提取
        if not profile_id:
            pid = _extract_profile_id(page.url)
            if pid:
                profile_id = pid
                log("EBSCO", f"Profile ID detected after navigation: {profile_id}")

        # ===== 执行搜索 =====
        journal = params.get("journal", "")
        if journal:
            log("EBSCO", f"Journal filter: {journal}")

        log("EBSCO", f"Searching: {keyword}")

        # 尝试在搜索框输入关键词
        search_input = None
        for selector in ['#search-autocomplete-1-input', 'textarea',
                         'input[type="text"]',
                         'input[type="search"]', '[role="searchbox"] input',
                         'input[placeholder*="search" i]', 'input[placeholder*="搜索" i]']:
            try:
                el = page.locator(selector).first
                if await el.is_visible(timeout=2000):
                    search_input = el
                    log("EBSCO", f"Found search input via: {selector}")
                    break
            except Exception:
                continue

        if search_input:
            await search_input.click()
            await search_input.fill(keyword)
            await page.wait_for_timeout(1000)

            # 如果指定了期刊，填入 SO 过滤器和第二行
            if journal:
                log("EBSCO", f"Adding journal filter: {journal}")

                # 方法 A: 填入专门的 SO 出版物名称过滤输入框（最可靠）
                try:
                    so_limiter = page.locator('#SO-edit-limiter')
                    if await so_limiter.is_visible(timeout=2000):
                        await so_limiter.click()
                        await so_limiter.fill(journal)
                        log("EBSCO", "  Filled SO publication limiter")
                except Exception as e:
                    log("EBSCO", f"  SO limiter not available: {e}")

                # 方法 B: 同时填入第二行搜索框（双重保障）
                try:
                    row2 = page.locator('#search-autocomplete-2-input')
                    if await row2.is_visible(timeout=2000):
                        await row2.click()
                        await row2.fill(journal)
                        log("EBSCO", "  Also filled journal in search row 2")
                except Exception as e:
                    log("EBSCO", f"  Row 2 not available: {e}")

            # 尝试勾选 Full Text / 全文限定
            log("EBSCO", "Checking full-text limiter...")
            ft_checked = False
            for ft_text in ["Full Text", "全文", "full text", "PDF Full Text"]:
                try:
                    ft_label = page.locator(f'label:has-text("{ft_text}")').first
                    if await ft_label.is_visible(timeout=1500):
                        cb_id = await ft_label.get_attribute("for")
                        if cb_id:
                            cb = page.locator(f'#{cb_id}')
                            is_checked = await cb.is_checked() if await cb.is_visible(timeout=1000) else False
                        else:
                            is_checked = await ft_label.locator('input[type="checkbox"]').first.is_checked() if await ft_label.locator('input[type="checkbox"]').first.is_visible(timeout=1000) else False
                        if not is_checked:
                            await ft_label.click()
                            log("EBSCO", f"  Checked '{ft_text}' limiter")
                        else:
                            log("EBSCO", f"  '{ft_text}' already checked")
                        ft_checked = True
                        break
                except Exception:
                    continue

            # 也尝试勾选 Peer Reviewed / 同行评审
            for pr_text in ["Scholarly", "Peer Reviewed", "同行评审", "学术"]:
                try:
                    pr_label = page.locator(f'label:has-text("{pr_text}")').first
                    if await pr_label.is_visible(timeout=1000):
                        cb_id = await pr_label.get_attribute("for")
                        if cb_id:
                            cb = page.locator(f'#{cb_id}')
                            is_checked = await cb.is_checked() if await cb.is_visible(timeout=500) else False
                        else:
                            is_checked = await pr_label.locator('input[type="checkbox"]').first.is_checked() if await pr_label.locator('input[type="checkbox"]').first.is_visible(timeout=500) else False
                        if not is_checked:
                            await pr_label.click()
                            log("EBSCO", f"  Checked '{pr_text}' limiter")
                        break
                except Exception:
                    continue

            if not ft_checked:
                log("EBSCO", "  Full text checkbox not found, continuing anyway...")

            # 尝试设年份过滤
            try:
                # 查找年份输入框（Publication date range）
                year_from_sel = page.locator('input[name="yearfrom"], input[id*="yearfrom"], input[aria-label*="year" i]').first
                if await year_from_sel.is_visible(timeout=2000):
                    await year_from_sel.click()
                    await year_from_sel.fill(str(params["start_year"]))
                    log("EBSCO", f"Set start year: {params['start_year']}")
            except Exception:
                pass
            try:
                year_to_sel = page.locator('input[name="yearto"], input[id*="yearto"]').first
                if await year_to_sel.is_visible(timeout=2000):
                    await year_to_sel.click()
                    await year_to_sel.fill(str(params["end_year"]))
                    log("EBSCO", f"Set end year: {params['end_year']}")
            except Exception:
                pass

            # 点击搜索按钮
            search_btn = None
            for btn_text in ["搜索", "Search", "search", "检索"]:
                try:
                    btn = page.locator(f'button:has-text("{btn_text}")').first
                    if await btn.is_visible(timeout=1000):
                        search_btn = btn
                        break
                except Exception:
                    continue

            if search_btn:
                await search_btn.click()
            else:
                log("EBSCO", "Search button not found, pressing Enter...")
                await page.keyboard.press("Enter")
        else:
            log("EBSCO", "Search input not found, navigating via URL...")
            if profile_id and ebsco_domain:
                search_url = f"https://{ebsco_domain}/c/{profile_id}/search/advanced/filters?q={urllib.parse.quote(keyword)}"
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(3000)

        await page.wait_for_timeout(5000)

        # ===== 提取文章列表 =====
        log("EBSCO", "Extracting articles from results page...")
        await page.wait_for_timeout(3000)

        articles = await page.evaluate("""
        () => {
            var results = [];
            var seen = {};

            // Strategy 1: EBSCO result items (newer layout)
            var items = document.querySelectorAll('[data-result-item], [class*=result-item], [class*=search-result]');
            items.forEach(function(c) {
                var link = c.querySelector('a[href*="detail"]') || c.querySelector('a[href*="details"]') || c.querySelector('a[href*="/c/"]');
                if (!link) link = c.querySelector('a');
                if (link && link.href) {
                    var m = link.href.match(/\\/details?\\/([a-z0-9_]+)/) || link.href.match(/\\/record\\/([a-z0-9_]+)/);
                    var title = (link.textContent || '').trim() || (c.querySelector('[class*=title]')?.textContent || '').trim();
                    // Look for PDF links in this result item
                    var pdfLink = '';
                    var pdfAnchor = c.querySelector('a[href*="fulltext/pdf"], a[href*="pdf"], a[href*="download"]');
                    if (pdfAnchor) pdfLink = pdfAnchor.href;
                    if (m && !seen[m[1]] && title.length > 5) {
                        seen[m[1]] = true;
                        results.push({id: m[1], title: title.substring(0, 200), pdf: pdfLink});
                    }
                }
            });

            // Strategy 2: Look for any detail link
            if (results.length === 0) {
                var links = document.querySelectorAll('a[href*="detail"], a[href*="details"]');
                links.forEach(function(link) {
                    var m = (link.href || '').match(/\\/details?\\/([a-z0-9_]+)/);
                    var title = (link.textContent || '').trim();
                    if (m && title.length > 10 && !seen[m[1]]) {
                        seen[m[1]] = true;
                        // Check nearby elements for PDF links
                        var parent = link.parentElement;
                        var pdfLink = parent ? (parent.querySelector('a[href*="fulltext/pdf"], a[href*=".pdf"], a[href*="download"]')?.href || '') : '';
                        results.push({id: m[1], title: title.substring(0, 200), pdf: pdfLink});
                    }
                });
            }

            // Strategy 3: Table/list layout (older EBSCO)
            if (results.length === 0) {
                var rows = document.querySelectorAll('tr, li[class*=result], div[class*=article]');
                rows.forEach(function(row) {
                    var link = row.querySelector('a[href*="detail"], a[href*="details"]') || row.querySelector('a');
                    if (link) {
                        var t = (link.textContent || '').trim();
                        var h = link.href || '';
                        if (t.length > 15 && h) {
                            var idMatch = h.match(/\\/details?\\/([a-z0-9_]+)/) || h.match(/\\/record\\/([a-z0-9_]+)/);
                            var id = idMatch ? idMatch[1] : 'id_' + t.substring(0, 20).replace(/\\\\W/g, '_');
                            if (!seen[id]) {
                                seen[id] = true;
                                var pdfL = row.querySelector('a[href*="fulltext/pdf"], a[href*=".pdf"], a[href*="download"]')?.href || '';
                                results.push({id: id, title: t.substring(0, 200), pdf: pdfL});
                            }
                        }
                    }
                });
            }

            // Strategy 4: Grab all article-like links
            if (results.length === 0) {
                var allLinks = document.querySelectorAll('a');
                allLinks.forEach(function(el) {
                    var t = (el.textContent || '').trim();
                    var h = el.href || '';
                    if (t.length > 20 && h) {
                        var idMatch = h.match(/\\/details?\\/([a-z0-9_]+)/) || h.match(/\\/record\\/([a-z0-9_]+)/);
                        if (idMatch && !seen[idMatch[1]]) {
                            seen[idMatch[1]] = true;
                            results.push({id: idMatch[1], title: t.substring(0, 200), pdf: ''});
                        }
                    }
                });
            }

            return results;
        }
        """)
        log("EBSCO", f"Found {len(articles)} articles")
        if not articles:
            # 输出页面内容片段用于调试
            snippet = await page.evaluate("document.body?.innerText?.substring(0, 500) || 'no body'")
            log("EBSCO", f"Page content snippet: {snippet[:200]}")
            log("EBSCO", "No articles found. Possible reasons:")
            log("EBSCO", "  1. VPN/proxy not properly connected")
            log("EBSCO", "  2. Wrong profile ID (current: " + (profile_id or "none") + ")")
            log("EBSCO", "  3. EBSCO page layout changed")
            log("EBSCO", "  4. Institutional login required")
            sp("[EBSCO] Tip: Open EBSCO in Chrome manually, then retry.")
            return

        for a in articles[:10]:
            sp(f"  [{a['id']}] {a['title'][:60]}")

        # ===== 下载文章 =====
        failed = FailedRecord()
        downloaded = []

        for i, article in enumerate(articles[: params["count"]]):
            rec_id = article["id"]
            title = article.get("title", f"article_{rec_id}") or f"article_{rec_id}"
            safe_title = safe_filename(title, 50).replace(" ", "_")
            fname = f"{i+1:02d}_{safe_title}.pdf"
            fpath = os.path.join(output_dir, fname)

            log("EBSCO", f"  [{i+1}/{min(params['count'], len(articles))}] {title[:50]}...")

            # 尝试直接从搜索结果中的 PDF 链接下载
            pdf_url_from_search = article.get("pdf", "")
            if pdf_url_from_search:
                log("EBSCO", "  Found PDF link in search results, trying direct download...")
                try:
                    resp = await page.goto(pdf_url_from_search, wait_until="domcontentloaded", timeout=30000)
                    if resp:
                        body = await resp.body()
                        if body[:5] == b"%PDF-" and len(body) > 50000:
                            with open(fpath, "wb") as f:
                                f.write(body)
                            sz = len(body) // 1024
                            downloaded.append({"file": fname, "title": title, "size_kb": sz})
                            log("EBSCO", f"  ✓ {sz}KB [{len(downloaded)}/{params['count']}]")
                            continue
                except Exception as e:
                    log("EBSCO", f"  direct PDF link failed: {e}")

            # 构建详情页 URL
            if profile_id and ebsco_domain:
                detail_url = f"https://{ebsco_domain}/c/{profile_id}/search/details/{rec_id}"
            else:
                detail_url = f"https://search.ebscohost.com/login.aspx?direct=true&db=asn&AN={rec_id}"

            try:
                await page.goto(detail_url, wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(5000)
            except Exception:
                log("EBSCO", f"  detail page timeout for {rec_id}, skipping...")
                failed.add(title=title, source="EBSCO", reason="detail page timeout")
                continue

            # 获取详情页上的准确标题
            actual_title = await _get_article_title(page, rec_id)
            if actual_title and len(actual_title) > len(title):
                title = actual_title

            # ===== 多策略下载 =====
            pdf_saved = False

            # 策略1: button[value="download"] + 弹框 + API拦截
            log("EBSCO", "  Trying standard download button...")
            # 先用 expect_response 设置等待，再点击按钮
            try:
                async with page.expect_response(
                    lambda r: "/fulltext/pdf" in r.url, timeout=30000
                ) as resp_info:
                    btn_found = await page.evaluate("""() => {
                        var btn = document.querySelector('button[value="download"]');
                        if (btn) { btn.click(); return true; }
                        return false;
                    }""")
                    if btn_found:
                        await page.wait_for_timeout(3000)
                        # 点击确认按钮
                        await page.evaluate(
                            "document.querySelector('button[data-auto=\"bulk-download-modal-download-button\"]')?.click()"
                        )
                        # 等待响应
                        response = await resp_info.value
                        body = await response.body()
                        if body[:5] == b"%PDF-" and len(body) > 50000:
                            with open(fpath, "wb") as f:
                                f.write(body)
                            sz = len(body) // 1024
                            downloaded.append({"file": fname, "title": title, "size_kb": sz})
                            log("EBSCO", f"  ✓ {sz}KB [{len(downloaded)}/{params['count']}]")
                            pdf_saved = True
            except Exception as e:
                log("EBSCO", f"  Strategy 1 failed: {e}")

            # 策略2: 搜索页面上所有可能的 PDF 入口
            if not pdf_saved:
                log("EBSCO", "  Trying alternative download methods...")
                try:
                    # 先看看页面上有什么可点
                    dl_info = await page.evaluate("""() => {
                        var info = {buttons: [], links: []};
                        // 所有按钮
                        var btns = document.querySelectorAll('button, [role="button"], [class*="btn"]');
                        btns.forEach(function(b, i) {
                            var t = (b.textContent || '').trim().toLowerCase();
                            if (t.length > 0 && t.length < 30)
                                info.buttons.push({idx:i, text:t.substring(0, 30), tag:b.tagName});
                        });
                        // PDF/全文链接
                        var links = document.querySelectorAll('a[href*=".pdf"], a[href*="fulltext"], a[href*="download"]');
                        links.forEach(function(l) {
                            info.links.push({href: (l.href || '').substring(0, 120), text: (l.textContent || '').trim().substring(0, 30)});
                        });
                        // embed/iframe
                        info.embed = document.querySelector('embed[type="application/pdf"]')?.src || '';
                        info.iframe = document.querySelector('iframe[src*="pdf"]')?.src || '';
                        return info;
                    }""")
                    log("EBSCO", f"    Page buttons: {[b['text'] for b in dl_info['buttons']][:8]}")
                    if dl_info["links"]:
                        log("EBSCO", f"    PDF links: {[l['href'][:60] for l in dl_info['links']]}")
                    if dl_info["embed"]:
                        log("EBSCO", f"    PDF embed: {dl_info['embed'][:80]}")

                    # 尝试直接链接下载
                    pdf_target = dl_info["embed"] or dl_info["iframe"] or ""
                    if not pdf_target and dl_info["links"]:
                        pdf_target = dl_info["links"][0]["href"]

                    if pdf_target:
                        log("EBSCO", f"    Trying direct PDF: {pdf_target[:80]}...")
                        try:
                            resp = await page.goto(pdf_target, wait_until="domcontentloaded", timeout=30000)
                            if resp:
                                body = await resp.body()
                                if body[:5] == b"%PDF-" and len(body) > 50000:
                                    with open(fpath, "wb") as f:
                                        f.write(body)
                                    sz = len(body) // 1024
                                    downloaded.append({"file": fname, "title": title, "size_kb": sz})
                                    log("EBSCO", f"  ✓ {sz}KB")
                                    pdf_saved = True
                                    # 回到详情页继续下一个
                                    await page.goto(detail_url, wait_until="domcontentloaded", timeout=15000)
                                    await page.wait_for_timeout(2000)
                        except Exception as e2:
                            log("EBSCO", f"    Direct link failed: {e2}")
                            await page.goto(detail_url, wait_until="domcontentloaded", timeout=15000)
                            await page.wait_for_timeout(2000)

                    # 尝试点击非标准按钮
                    if not pdf_saved:
                        for btn_text_keyword in ["pdf", "download", "full text", "全文", "下载", "fulltext"]:
                            try:
                                btn = page.locator(f'button').filter(has_text=btn_text_keyword).first
                                if await btn.is_visible(timeout=1000):
                                    log("EBSCO", f"    Clicking button with text containing '{btn_text_keyword}'...")
                                    # 设置响应等待
                                    try:
                                        async with page.expect_response(
                                            lambda r: "fulltext" in r.url or ".pdf" in r.url, timeout=25000
                                        ) as resp_info2:
                                            await btn.click()
                                            await page.wait_for_timeout(5000)
                                            response2 = await resp_info2.value
                                            body2 = await response2.body()
                                            if body2[:5] == b"%PDF-" and len(body2) > 50000:
                                                with open(fpath, "wb") as f:
                                                    f.write(body2)
                                                sz = len(body2) // 1024
                                                downloaded.append({"file": fname, "title": title, "size_kb": sz})
                                                log("EBSCO", f"  ✓ {sz}KB via {btn_text_keyword}")
                                                pdf_saved = True
                                                break
                                    except Exception:
                                        pass
                                        # 可能页面跳转了，取消弹框等
                                    await page.wait_for_timeout(2000)
                            except Exception:
                                continue

                except Exception as e:
                    log("EBSCO", f"  Alternative methods error: {e}")

            if not pdf_saved:
                failed.add(title=title, source="EBSCO",
                           reason="all download methods failed",
                           landing_url=detail_url)

            await page.wait_for_timeout(1000)

        log("EBSCO", f"Done! Downloaded {len(downloaded)} papers to {os.path.abspath(output_dir)}")
        if failed.count > 0:
            xlsx = failed.save_xlsx(output_dir)
            log("EBSCO", f"Failed records: {xlsx} ({failed.count} papers)")
        for r in downloaded:
            sp(f"  {r['file']}  ({r['size_kb']} KB)")

        # 保存元数据
        meta = {
            "keyword": params["keyword"],
            "year_range": year_range,
            "profile_id": profile_id,
            "vpn_domain": vpn_domain,
            "download_time": datetime.now(timezone.utc).isoformat(),
            "papers": downloaded,
        }
        meta_path = os.path.join(output_dir, "papers_list.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        log("EBSCO", f"Metadata saved to {meta_path}")

    finally:
        if browser:
            await browser.close()
        if p:
            await p.stop()


def main(args_text: str):
    """同步入口"""
    import asyncio
    asyncio.run(main_async(args_text))


if __name__ == "__main__":
    args = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else ""
    main(args)
