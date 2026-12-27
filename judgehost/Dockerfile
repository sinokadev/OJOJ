FROM domjudge/judgehost:9.0.1

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 pypy3 \
    && rm -rf /var/lib/apt/lists/* \
    && cp /etc/resolv.conf /chroot/domjudge/etc/resolv.conf \
    && chroot /chroot/domjudge sh -c "apt-get update && apt-get install -y --no-install-recommends python3 pypy3 && rm -rf /var/lib/apt/lists/*" \
    && rm -f /chroot/domjudge/etc/resolv.conf
