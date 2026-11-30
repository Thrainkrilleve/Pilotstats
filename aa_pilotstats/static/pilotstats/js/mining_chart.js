/*
 * My Mining: estimated ISK per EVE week, stacked by kind (ore, moon ore, ice, gas).
 *
 * Data comes from json_script "pstats-mining-data" ({labels, series: [{kind,
 * label, isk}]}). Chart.js is Alliance Auth's own bundle; colors follow the
 * page's CSS variables.
 */
(function () {
    "use strict";

    function iskShort(value) {
        var units = [[1e12, "T"], [1e9, "B"], [1e6, "M"], [1e3, "K"]];
        for (var i = 0; i < units.length; i++) {
            if (Math.abs(value) >= units[i][0]) {
                return (value / units[i][0]).toFixed(1) + units[i][1];
            }
        }
        return String(Math.round(value));
    }

    function draw() {
        var canvas = document.getElementById("pstats-mining-chart");
        var source = document.getElementById("pstats-mining-data");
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
        var data = JSON.parse(source.textContent);
        var style = getComputedStyle(canvas.closest(".pilotstats-app") || document.body);
        function css(name, fallback) {
            var value = style.getPropertyValue(name).trim();
            return value || fallback;
        }
        var text = css("--bs-secondary-color", "#6c757d");
        var grid = css("--bs-border-color-translucent", "rgba(128,128,128,0.2)");
        var colors = {
            ore: css("--pstats-series-3", "#ffc107"),
            moon: css("--pstats-series-2", "#dc3545"),
            ice: css("--pstats-series-1", "#0dcaf0"),
            gas: css("--pstats-series-4", "#198754"),
        };

        var datasets = data.series
            .filter(function (series) { return series.isk.some(function (v) { return v > 0; }); })
            .map(function (series) {
                return {
                    label: series.label,
                    data: series.isk,
                    backgroundColor: colors[series.kind] || text,
                    borderWidth: 0,
                    stack: "isk",
                };
            });

        new window.Chart(canvas, {
            type: "bar",
            data: { labels: data.labels, datasets: datasets },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                interaction: { mode: "index", intersect: false },
                scales: {
                    x: { stacked: true, ticks: { color: text }, grid: { color: grid } },
                    y: {
                        stacked: true,
                        beginAtZero: true,
                        ticks: { color: text, callback: iskShort },
                        grid: { color: grid },
                    },
                },
                plugins: {
                    legend: { labels: { color: text } },
                    tooltip: {
                        callbacks: {
                            label: function (item) {
                                return item.dataset.label + ": " + iskShort(item.raw) + " ISK";
                            },
                        },
                    },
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
