/*
 * My Stats: one weapon's weekly DPS (left axis) and hit rate % (right axis).
 *
 * Data comes from json_script "pstats-weapon-data" ({labels, weapons: [{weapon,
 * dps, hit_rate}]}; null for weeks the weapon wasn't fired). The
 * #pstats-weapon-pick select chooses the weapon by index. Chart.js is Alliance
 * Auth's own bundle; colors follow the page's CSS variables.
 */
(function () {
    "use strict";

    function draw() {
        var canvas = document.getElementById("pstats-weapon-chart");
        var source = document.getElementById("pstats-weapon-data");
        var pick = document.getElementById("pstats-weapon-pick");
        if (!canvas || !source || !pick) {
            return;
        }
        var wrap = canvas.parentElement;
        if (typeof window.Chart === "undefined") {
            wrap.style.height = "auto";
            wrap.textContent = wrap.dataset.unavailable;
            wrap.classList.add("text-body-secondary", "small");
            pick.disabled = true;
            return;
        }
        var data = JSON.parse(source.textContent);
        if (!data.weapons || !data.weapons.length) {
            return;
        }
        var style = getComputedStyle(canvas.closest(".pilotstats-app") || document.body);
        function css(name, fallback) {
            var value = style.getPropertyValue(name).trim();
            return value || fallback;
        }
        var text = css("--bs-secondary-color", "#6c757d");
        var grid = css("--bs-border-color-translucent", "rgba(128,128,128,0.2)");
        var dpsColor = css("--pstats-out", "#0dcaf0");
        var hitColor = css("--pstats-rep", "#20c997");

        function line(label, values, axis, color) {
            return {
                label: label,
                data: values,
                yAxisID: axis,
                borderColor: color,
                backgroundColor: color,
                borderWidth: 2,
                pointRadius: 3,
                spanGaps: false,
                tension: 0.25,
            };
        }

        function datasets(index) {
            var weapon = data.weapons[index] || data.weapons[0];
            return [
                line(wrap.dataset.labelDps, weapon.dps, "y", dpsColor),
                line(wrap.dataset.labelHit, weapon.hit_rate, "hit", hitColor),
            ];
        }

        var chart = new window.Chart(canvas, {
            type: "line",
            data: { labels: data.labels, datasets: datasets(0) },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                interaction: { mode: "index", intersect: false },
                scales: {
                    x: { ticks: { color: text }, grid: { color: grid } },
                    y: {
                        beginAtZero: true,
                        position: "left",
                        ticks: { color: dpsColor },
                        grid: { color: grid },
                        title: { display: true, text: wrap.dataset.labelDps, color: text },
                    },
                    hit: {
                        beginAtZero: true,
                        max: 100,
                        position: "right",
                        ticks: { color: hitColor, callback: function (value) { return value + "%"; } },
                        grid: { drawOnChartArea: false },
                        title: { display: true, text: wrap.dataset.labelHit, color: text },
                    },
                },
                plugins: {
                    legend: { labels: { color: text, usePointStyle: true, pointStyle: "line" } },
                    tooltip: {
                        callbacks: {
                            label: function (item) {
                                if (item.raw === null) {
                                    return item.dataset.label + ": —";
                                }
                                var shown = item.dataset.yAxisID === "hit" ? item.raw + "%" : String(Math.round(item.raw));
                                return item.dataset.label + ": " + shown;
                            },
                        },
                    },
                },
            },
        });

        pick.addEventListener("change", function () {
            chart.data.datasets = datasets(parseInt(pick.value, 10) || 0);
            chart.update();
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", draw);
    } else {
        draw();
    }
})();
