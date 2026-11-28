/*
 * Compare page chart: damage dealt per second for each compared session,
 * lined up on minutes since that session's first event.
 *
 * Data comes from json_script "pstats-compare-data": one entry per session
 * with a timeline, {label, bucket, dps: [...]}, in the page's column order
 * minus sessions without a timeline. Each entry's color index (`series`) is
 * its column's, so a line matches the swatch over its column. Chart.js is
 * Alliance Auth's own bundle.
 */
(function () {
    "use strict";

    var FALLBACKS = ["#0dcaf0", "#dc3545", "#ffc107", "#198754"];

    function draw() {
        var canvas = document.getElementById("pstats-compare-chart");
        var source = document.getElementById("pstats-compare-data");
        if (!canvas || !source) {
            return;
        }
        var wrap = canvas.parentElement;
        if (typeof window.Chart === "undefined") {
            wrap.style.height = "auto";
            wrap.textContent = wrap.dataset.unavailable;
            wrap.classList.add("text-body-secondary", "small");
            return;
        }

        var style = getComputedStyle(canvas.closest(".pilotstats-app") || document.body);
        function css(name, fallback) {
            var value = style.getPropertyValue(name).trim();
            return value || fallback;
        }
        var text = css("--bs-secondary-color", "#6c757d");
        var grid = css("--bs-border-color-translucent", "rgba(128,128,128,0.2)");

        var datasets = JSON.parse(source.textContent).map(function (line) {
            var index = (line.series || 1) - 1;
            var color = css("--pstats-series-" + (index + 1), FALLBACKS[index % FALLBACKS.length]);
            var minutes = line.bucket / 60;
            return {
                label: line.label,
                data: line.dps.map(function (value, i) {
                    return { x: Math.round(i * minutes * 10) / 10, y: value };
                }),
                borderColor: color,
                backgroundColor: color,
                borderWidth: 2,
                pointRadius: 0,
                pointHitRadius: 6,
                tension: 0.25,
            };
        });

        new window.Chart(canvas, {
            type: "line",
            data: { datasets: datasets },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                parsing: false,
                interaction: { mode: "nearest", axis: "x", intersect: false },
                scales: {
                    x: {
                        type: "linear",
                        beginAtZero: true,
                        ticks: { color: text, maxTicksLimit: 12 },
                        grid: { color: grid },
                        title: { display: true, text: wrap.dataset.labelMinutes, color: text },
                    },
                    y: {
                        beginAtZero: true,
                        ticks: { color: text },
                        grid: { color: grid },
                        title: { display: true, text: wrap.dataset.labelAxis, color: text },
                    },
                },
                plugins: {
                    legend: { labels: { color: text, usePointStyle: true, pointStyle: "line" } },
                },
            },
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", draw);
    } else {
        draw();
    }
})();
