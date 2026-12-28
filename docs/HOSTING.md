# Put Ledgermatch on a server

The server speaks plain HTTP and belongs behind a proxy with HTTPS. The settings below hold for `demo` and
for `serve`:

| Setting | Value | Without it |
|---|---|---|
| `--https` or `LEDGERMATCH_HTTPS=1` | always, once the site has HTTPS | the cookie also travels over plain HTTP |
| `--proxy` or `LEDGERMATCH_PROXY` | the exact address or network of the proxy, such as `127.0.0.1` or `10.0.0.0/8` | all visitors count as one address and share its limits; a warning says so at the start |
| `--host` | `0.0.0.0` only if the proxy is on another machine | only this machine can connect |
| `--minutes` (demo) | 60 | books go after 60 minutes without a click |

The program refuses `--proxy *`, because then everybody could choose their own address.

What the proxy must do:

1. Overwrite `X-Forwarded-For` with the address of the visitor, not add to it.
2. Pass the `Host` header on.
3. Refuse a request body above 3 MB for the demo, and above 21 MB for `serve`.
4. End every request after 60 seconds. This one is required: the program itself waits for ever, and a
   request that never ends keeps its demo books.
5. Limit one address to 20 requests a second, with 40 in a burst, and to 20 at once. A first visit loads
   one page and five files. The program answers at most 10 requests at once in the same demo books.

Give the site an IPv4 address only, no AAAA record. That is a recommendation. The limits below count a /56
of IPv6 as one address, but some providers hand out a /48, which is 256 of them.

What the host must do:

1. Run one process. The limits and the demo books are in its memory.
2. Allow 2 GB of memory and restart the program when it ends. Up to three files are read at once, each in
   a process with at most 300 MB in the demo and 1,000 MB in `serve`. For `serve` allow 4 GB.
3. Allow the demo 4 GB in the temporary folder: 60 visitors with 20 MB each, twice that for a moment.
4. Stop it with SIGTERM, and give it 10 seconds. The demo then removes its files. After a hard stop the
   next start removes them, if it has the same temporary folder.
5. For `serve`: make a backup of the database. The program does not make one.

With Docker, for a proxy in the network 172.17.0.0/16:

```
docker run -d --restart unless-stopped --memory 2g -p 127.0.0.1:4320:4320 \
  -e LEDGERMATCH_HTTPS=1 -e LEDGERMATCH_PROXY=172.17.0.0/16 ledgermatch
```

What one address may do in an hour in the demo: 20 new books, 60 sign-ins, 30 uploads, 60 readings of a
file, 60 matching runs, 40 reports. There is no total for all addresses, because a stranger could use it up
for everybody. One address has 8 of the 60 places at most. When all are taken, the address with the most
gives one up, down to two.

With 40 visitors who all came in the same second and clicked twice a second, nothing was refused. The server
took 339 MB, the disk 71 MB. A typical request took 138 ms, 95 of 100 were under 4.2 s, the slowest took
6.1 s: all 40 signed in and opened their files at once and stood in line. The full output is in [DEMO-LOAD.txt](DEMO-LOAD.txt).
