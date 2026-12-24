import socket
import threading
import time
from unittest import mock

import cold_memory
import cold_memory_fetch as fetch
import cold_memory_web as web
from tests.test_collections import Base

PAGE = "<html><head><title>x</title></head><body><nav>menu</nav><aside>side</aside><main>{}</main></body></html>"


class Site:
    """Answers like web.get, from a dictionary of address to body, status or redirect."""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def __call__(self, url, limit):
        self.asked.append(url)
        found = self.pages.get(url, 404)
        if isinstance(found, int):
            return found, {}, b""
        if found.startswith("-> "):
            return 301, {"location": found[3:]}, b""
        kind = "text/plain" if url.endswith(".txt") else "text/html; charset=utf-8"
        return 200, {"content-type": kind}, found.encode()[:limit]


class WebTest(Base):
    def store(self, pages, url="https://docs.example.com/guide/", **kwargs):
        self.site = Site(pages)
        return web.fetch(self.db, "kit", "latest", url, get=self.site, pause=0, **kwargs)

    def sources(self):
        return [name for name, _ in cold_memory.list_files(self.db, "kit", "latest")]

    def test_a_crawl_stays_in_its_folder_and_keeps_headings(self):
        base = "https://docs.example.com"
        result = self.store({
            base + "/guide/": PAGE.format("<h1>Guide</h1><a href='start?x=1#top'>s</a><a href='/blog/'>b</a>"
                                          "<a href='https://evil.example/guide/'>e</a><a href='mailto:a@b.c'>m</a>"),
            base + "/guide/start": PAGE.format("<h2>Saving results</h2><p>Use the amber store.</p>"
                                               "<pre># not a heading\n</pre>"),
            base + "/blog/": PAGE.format("violet")})
        self.assertEqual((result["added"], self.sources()), (2, ["guide/index.html", "guide/start.html"]))
        self.assertEqual([u for u in self.site.asked if "evil" in u or "blog" in u], [])
        hit = cold_memory.search(self.db, "save in the amber store")["matches"][0]
        self.assertEqual((hit["title"], hit["source"]), ("Saving results", "kit/guide/start.html"))
        self.assertEqual(cold_memory.search(self.db, "menu side")["matches"], [])
        stored, = cold_memory.list_collections(self.db)
        self.assertEqual((stored["origin"], stored["repo"], stored["refresh_days"]),
                         (base + "/guide/", base + "/guide/", cold_memory.REFRESH_DAYS))

    def test_robots_rules_are_obeyed(self):
        base = "https://docs.example.com"
        self.store({base + "/robots.txt": "User-agent: *\nDisallow: /guide/private",
                    base + "/guide/": PAGE.format("amber <a href='private/a'>p</a>"),
                    base + "/guide/private/a": PAGE.format("violet")})
        self.assertNotIn(base + "/guide/private/a", self.site.asked)
        with self.assertRaisesRegex(ValueError, "robots.txt"):
            self.store({base + "/robots.txt": "User-agent: *\nDisallow: /", base + "/guide/": PAGE.format("amber")})

    def test_a_ready_made_text_file_is_used_and_split_into_pages(self):
        base = "https://docs.example.com/"
        self.store({base + "llms-full.txt": "# First page\n\namber\n\n```\n# comment\n```\n\n# Second page\n\nviolet\n",
                    base: PAGE.format("unused")}, url=base)
        self.assertEqual(self.sources(), ["first-page.md", "second-page.md"])
        self.assertNotIn(base, self.site.asked)

    def test_the_page_limit_also_covers_the_ready_made_text_file(self):
        base = "https://docs.example.com/"
        result = self.store({base + "llms-full.txt": "# a\n" * 5000, base: PAGE.format("unused")}, url=base, max_pages=5)
        self.assertEqual((result["added"], result["limited"]), (5, True))
        text, taken = "# a\n" * 2_000_000, []
        import tracemalloc
        tracemalloc.start()
        for page in web.split_pages(text):
            taken.append(page)
            if len(taken) == 5:
                break
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertLess(peak, 1_000_000)

    def test_a_refresh_that_hits_the_limit_keeps_pages_it_did_not_reach(self):
        base = "https://docs.example.com/"
        text = "# One\n\namber\n\n# Two\n\nblue\n\n# Three\n\ncyan\n"
        self.store({base + "llms-full.txt": text}, url=base)
        result = self.store({base + "llms-full.txt": text.replace("amber", "violet")}, url=base, max_pages=2)
        self.assertEqual((result["limited"], result["updated"], result["removed"]), (True, 1, 0))
        self.assertEqual(self.sources(), ["one.md", "three.md", "two.md"])
        self.assertEqual(self.store({base + "llms-full.txt": "# One\n\namber\n"}, url=base)["removed"], 2)

    def test_an_address_of_a_page_means_the_folder_around_it(self):
        base = "https://docs.example.com/manual/"
        for page in ("index.jsp", "index.php", "start.html", "start.xhtml"):
            with self.subTest(page=page):
                self.store({base + page: PAGE.format("amber <a href='setup.html'>s</a>"),
                            base + "setup.html": PAGE.format("blue")}, url=base + page)
                self.assertIn("manual/setup.html", self.sources())

    def test_a_folder_with_a_dot_in_its_name_is_still_a_folder(self):
        base = "https://docs.example.com/manual/"
        self.store({base + "v3.0": f"-> {base}v3.0/", base + "llms-full.txt": "# Wrong\n\nviolet\n",
                    base + "v3.0/": PAGE.format("amber <a href='/manual/v2.0/'>old</a><a href='v3.1'>next</a>"),
                    base + "v3.0/v3.1": PAGE.format("cyan"), base + "v2.0/": PAGE.format("violet")}, url=base + "v3.0")
        self.assertEqual(self.sources(), ["manual/v3.0/index.html", "manual/v3.0/v3.1.html"])

    def test_a_web_page_served_in_place_of_the_text_file_is_ignored(self):
        base = "https://docs.example.com/"
        self.store({base + "llms-full.txt": "<!doctype html><html>not found</html>", base: PAGE.format("amber")}, url=base)
        self.assertEqual(self.sources(), ["index.html"])

    def test_a_passing_error_keeps_the_stored_pages(self):
        base = "https://docs.example.com/guide/"
        good = {base: PAGE.format("amber <a href='a'>a</a>"), base + "a": PAGE.format("violet")}
        self.store(good)
        with self.assertRaisesRegex(OSError, "503"):
            self.store({**good, base + "a": 503})
        self.assertEqual(len(self.sources()), 2)
        self.store({**good, base + "a": 404})
        self.assertEqual(self.sources(), ["guide/index.html"])

    def test_page_limit_is_reported(self):
        base = "https://docs.example.com/guide/"
        links = "".join(f"<a href='p{n}'>x</a>" for n in range(20))
        result = self.store({base: PAGE.format("amber" + links), **{f"{base}p{n}": PAGE.format("blue") for n in range(20)}},
                            max_pages=5)
        self.assertEqual((result["added"], result["limited"]), (5, True))

    def test_redirects_may_not_leave_the_site(self):
        base = "https://docs.example.com/guide/"
        self.store({base: PAGE.format("amber <a href='a'>a</a><a href='b'>b</a>"), base + "a": "-> https://evil.example/x",
                    base + "b": "-> /guide/c", base + "c": PAGE.format("violet")})
        self.assertEqual(self.sources(), ["guide/c.html", "guide/index.html"])
        self.assertNotIn("https://evil.example/x", self.site.asked)

    def test_an_address_without_its_last_slash_still_means_that_folder(self):
        base = "https://docs.example.com"
        self.store({base + "/guide": f"-> {base}/guide/", base + "/guide/": PAGE.format("amber <a href='/blog/x'>b</a>"),
                    base + "/blog/x": PAGE.format("violet")}, url=base + "/guide")
        self.assertEqual(self.sources(), ["guide/index.html"])
        self.assertNotIn(base + "/blog/x", self.site.asked)

    def test_hidden_parent_folders_in_links_are_refused(self):
        base = "https://docs.example.com/guide/"
        self.store({base: PAGE.format("amber <a href='%2e%2e/private'>x</a><a href='a%2f..%2f..%2fb'>y</a>")})
        self.assertEqual([url for url in self.site.asked if ".." in url or "2e" in url or "private" in url], [])

    def test_moved_robots_rules_are_followed_on_the_same_site_only(self):
        base = "https://docs.example.com"
        rules = {base + "/rules.txt": "User-agent: *\nDisallow: /guide/", base + "/guide/": PAGE.format("amber")}
        with self.assertRaisesRegex(ValueError, "robots.txt"):
            self.store({**rules, base + "/robots.txt": "-> /rules.txt"})
        with self.assertRaisesRegex(ValueError, "robots.txt"):
            self.store({base + "/robots.txt": "-> /rules?site=guide", base + "/guide/": PAGE.format("amber"),
                        base + "/rules?site=guide": "User-agent: *\nDisallow: /guide/"})
        with self.assertRaisesRegex(ValueError, "robots.txt"):
            self.store({**rules, base + "/robots.txt": "-> https://evil.example/robots.txt"})

    def test_a_text_file_with_endless_short_lines_is_refused_cheaply(self):
        import tracemalloc
        text = "# a\n" + "x\n" * 3_000_000
        tracemalloc.start()
        pages = list(web.split_pages(text))
        peak = tracemalloc.get_traced_memory()[1]
        with self.assertRaisesRegex(ValueError, "too many lines"):
            cold_memory.readable(*pages[0])
        peak = max(peak, tracemalloc.get_traced_memory()[1])
        tracemalloc.stop()
        self.assertLess(peak, 60_000_000)

    def test_a_server_that_drips_its_answer_is_cut_off(self):
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)

        def drip():
            try:
                for byte in b"HTTP/1.1 200 OK\r\nX: " + b"y" * 200:
                    theirs.sendall(bytes([byte]))
                    time.sleep(0.05)
            except OSError:
                pass

        def connect(link):
            link.sock = ours
        threading.Thread(target=drip, daemon=True).start()
        start = time.monotonic()
        with mock.patch.object(web.PublicConnection, "connect", connect), mock.patch.object(web, "REQUEST_SECONDS", 0.4):
            with self.assertRaisesRegex(OSError, "too long"):
                web.get("https://docs.example.com/", 1000)
        self.assertLess(time.monotonic() - start, 3)

    def test_a_stalled_name_lookup_is_cut_off_and_never_connects(self):
        done = threading.Event()

        def slow(*args, **kwargs):
            time.sleep(0.8)
            done.set()
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
        start = time.monotonic()
        with mock.patch.object(web.socket, "getaddrinfo", slow), mock.patch.object(web, "REQUEST_SECONDS", 0.2), \
                mock.patch.object(web.socket, "create_connection", side_effect=OSError("no")) as connect:
            with self.assertRaisesRegex(OSError, "too long"):
                web.get("https://docs.example.com/", 1000)
            self.assertLess(time.monotonic() - start, 0.6)
            done.wait(3)
            time.sleep(0.1)
            connect.assert_not_called()

    def test_a_connection_that_opens_too_late_is_not_used(self):
        done, context = threading.Event(), mock.MagicMock()

        def slow(*args, **kwargs):
            time.sleep(0.5)
            done.set()
            return mock.MagicMock()
        found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
        with mock.patch.object(web.socket, "getaddrinfo", return_value=found), mock.patch.object(web, "REQUEST_SECONDS", 0.2), \
                mock.patch.object(web.socket, "create_connection", slow), mock.patch.object(web, "tls", return_value=context):
            with self.assertRaisesRegex(OSError, "too long"):
                web.get("https://docs.example.com/", 1000)
            done.wait(3)
            time.sleep(0.2)
        context.wrap_socket.return_value.do_handshake.assert_not_called()

    def test_the_query_of_an_address_is_sent(self):
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        theirs.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

        def connect(link):
            link.sock = ours
        with mock.patch.object(web.PublicConnection, "connect", connect):
            self.assertEqual(web.get("https://docs.example.com/rules?site=guide", 100)[2], b"ok")
        self.assertTrue(theirs.recv(1000).startswith(b"GET /rules?site=guide HTTP/1.1"))

    def test_only_public_https_addresses_are_accepted(self):
        for url in ("http://docs.example.com/", "https://user:pw@docs.example.com/", "https://docs.example.com:8006/",
                    "https://192.168.1.10/", "https://[::1]/", "https://localhost/", "https://pve/", "file:///etc/passwd"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch.resolve("kit", "latest", url)

    def test_a_public_name_that_points_inside_the_home_network_is_refused(self):
        for address in ("192.168.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "::ffff:10.0.0.1", "fd00::1", "fec0::1"):
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            found = [(family, socket.SOCK_STREAM, 6, "", (address, 443))]
            with self.subTest(address=address), mock.patch.object(web.socket, "getaddrinfo", return_value=found), \
                    mock.patch.object(web.socket, "create_connection", side_effect=AssertionError("connected")):
                with self.assertRaisesRegex(ValueError, "not a public address"):
                    web.get("https://docs.example.com/", 1000)
