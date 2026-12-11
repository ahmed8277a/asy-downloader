(function () {
    var link = document.getElementById('link');
    var cta = document.getElementById('cta');
    var clearBtn = document.getElementById('clear');
    var errorBox = document.getElementById('error');
    var result = document.getElementById('result');
    var siteEl = document.getElementById('site');
    var thumb = document.getElementById('thumb');
    var play = document.getElementById('play');
    var titleEl = document.getElementById('title');
    var metaEl = document.getElementById('meta');
    var dl = document.getElementById('dl');
    var statusEl = document.getElementById('status');
    var mode = '720';
    var currentUrl = '';

    function showError(text) {
        errorBox.textContent = text;
        errorBox.hidden = false;
    }

    function clearError() {
        errorBox.hidden = true;
        errorBox.textContent = '';
    }

    function clock(seconds) {
        if (!seconds) return '';
        var m = Math.floor(seconds / 60);
        var s = seconds % 60;
        return m + ':' + (s < 10 ? '0' + s : s);
    }

    link.addEventListener('input', function () {
        clearBtn.hidden = !link.value;
    });

    link.addEventListener('keydown', function (event) {
        if (event.key === 'Enter') fetchInfo();
    });

    clearBtn.addEventListener('click', function () {
        link.value = '';
        clearBtn.hidden = true;
        result.hidden = true;
        currentUrl = '';
        clearError();
    });

    cta.addEventListener('click', fetchInfo);

    function fetchInfo() {
        var url = link.value.trim();
        clearError();
        if (!url) {
            showError('الصق لينك الفيديو الأول.');
            link.focus();
            return;
        }
        cta.disabled = true;
        cta.textContent = 'بجيب الفيديو...';
        fetch('/api/info?url=' + encodeURIComponent(url))
            .then(function (res) {
                return res.json().catch(function () { return {}; }).then(function (data) {
                    return { ok: res.ok, data: data };
                });
            })
            .then(function (out) {
                if (!out.ok) {
                    showError(out.data.message || 'حصلت مشكلة، جرب تاني.');
                    return;
                }
                currentUrl = url;
                render(out.data);
            })
            .catch(function () {
                showError('السيرفر مش راد. جرب تاني بعد شوية.');
            })
            .then(function () {
                cta.disabled = false;
                cta.textContent = 'هات الفيديو';
            });
    }

    function render(info) {
        siteEl.textContent = info.site || '';
        titleEl.textContent = info.title || 'فيديو';
        metaEl.textContent = [clock(info.duration), info.uploader].filter(Boolean).join(' · ');
        if (info.thumbnail) {
            thumb.onerror = function () {
                thumb.hidden = true;
                play.hidden = false;
            };
            thumb.src = info.thumbnail;
            thumb.hidden = false;
            play.hidden = true;
        } else {
            thumb.hidden = true;
            play.hidden = false;
        }
        statusEl.textContent = '';
        result.hidden = false;
        if (result.scrollIntoView) result.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    Array.prototype.forEach.call(document.querySelectorAll('.asy-chip[data-mode]'), function (btn) {
        btn.addEventListener('click', function () {
            mode = btn.getAttribute('data-mode');
            Array.prototype.forEach.call(document.querySelectorAll('.asy-chip[data-mode]'), function (other) {
                other.setAttribute('aria-pressed', String(other === btn));
            });
        });
    });

    dl.addEventListener('click', function () {
        if (!currentUrl) return;
        statusEl.textContent = 'بجهز الملف... أول طلب بعد نوم السيرفر بياخد حوالي دقيقة.';
        var frame = document.createElement('iframe');
        frame.style.display = 'none';
        frame.src = '/api/download?mode=' + encodeURIComponent(mode) + '&url=' + encodeURIComponent(currentUrl);
        document.body.appendChild(frame);
        window.setTimeout(function () { frame.remove(); }, 600000);
        window.setTimeout(function () {
            statusEl.textContent = 'لو مفيش حاجة نزلت، يبقى الطلب فشل. جرب تاني أو جرّب منصة تانية.';
        }, 25000);
    });
})();
