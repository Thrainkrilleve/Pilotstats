/*
 * My Uploads: the "Compare selected" checkboxes. Keeps the selection between
 * 2 and data-compare-max sessions (a session carried over from another
 * pilot's page counts as one), so the button only submits a valid pick.
 * The server checks the same limits; this only saves a round trip.
 */
(function () {
    "use strict";

    function setUp() {
        var form = document.querySelector("[data-compare-form]");
        if (!form) {
            return;
        }
        var max = parseInt(form.dataset.compareMax || "4", 10);
        var fixed = form.querySelectorAll("[data-compare-fixed]").length;
        var boxes = Array.prototype.slice.call(form.querySelectorAll('input[type="checkbox"][name="ids"]'));
        var button = form.querySelector("[data-compare-button]");

        function update() {
            var picked = fixed + boxes.filter(function (box) { return box.checked; }).length;
            boxes.forEach(function (box) {
                box.disabled = !box.checked && picked >= max;
            });
            if (button) {
                button.disabled = picked < 2;
            }
        }

        boxes.forEach(function (box) {
            box.addEventListener("change", update);
        });
        update();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", setUp);
    } else {
        setUp();
    }
})();
