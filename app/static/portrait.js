/* 竖屏取景页：在缩略图上拖拽 / 绘制主体框，写回像素输入框。
   纯增强——所有数值都能手工填写，表单本身即可提交。 */
(function () {
  "use strict";

  document.querySelectorAll(".portrait-frame").forEach(function (card) {
    var canvas = card.querySelector("[data-box-editor]");
    if (!canvas) return;
    var img = canvas.querySelector("img");
    var boxEl = canvas.querySelector(".pf-box");
    var inputX = card.querySelector('input[name^="box_x_"]');
    var inputY = card.querySelector('input[name^="box_y_"]');
    var inputW = card.querySelector('input[name^="box_w_"]');
    var inputH = card.querySelector('input[name^="box_h_"]');
    if (!img || !boxEl || !inputX) return;

    var natW = parseInt(card.dataset.naturalW, 10) || img.naturalWidth || 1;
    var natH = parseInt(card.dataset.naturalH, 10) || img.naturalHeight || 1;

    // 显示框尺寸与图片实际渲染尺寸的换算（object-fit: contain 上下留白）
    function imgRect() {
      var r = img.getBoundingClientRect();
      var box = canvas.getBoundingClientRect();
      var scale = Math.min(r.width / natW, r.height / natH);
      var dispW = natW * scale;
      var dispH = natH * scale;
      return {
        left: (r.left - box.left) + (r.width - dispW) / 2,
        top: (r.top - box.top) + (r.height - dispH) / 2,
        width: dispW,
        height: dispH,
        scale: scale
      };
    }

    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    function drawFromInputs() {
      var x = parseFloat(inputX.value);
      var y = parseFloat(inputY.value);
      var w = parseFloat(inputW.value);
      var h = parseFloat(inputH.value);
      if (!isFinite(x) || !isFinite(y) || !isFinite(w) || !isFinite(h) || w <= 0 || h <= 0) {
        boxEl.hidden = true;
        return;
      }
      var r = imgRect();
      boxEl.hidden = false;
      boxEl.style.left = (r.left + x * r.scale) + "px";
      boxEl.style.top = (r.top + y * r.scale) + "px";
      boxEl.style.width = (w * r.scale) + "px";
      boxEl.style.height = (h * r.scale) + "px";
    }

    function writeInputs(x, y, w, h) {
      inputX.value = Math.round(x);
      inputY.value = Math.round(y);
      inputW.value = Math.round(w);
      inputH.value = Math.round(h);
      drawFromInputs();
    }

    var drag = null;
    canvas.addEventListener("pointerdown", function (e) {
      if (e.button !== 0) return;
      var r = imgRect();
      var box = canvas.getBoundingClientRect();
      var px = e.clientX - box.left - r.left;
      var py = e.clientY - box.top - r.top;
      if (px < 0 || py < 0 || px > r.width || py > r.height) return;
      e.preventDefault();
      canvas.setPointerCapture(e.pointerId);
      drag = {
        mode: "draw",
        startX: px / r.scale,
        startY: py / r.scale,
        rect: r
      };
      boxEl.hidden = false;
      boxEl.style.left = (r.left + px) + "px";
      boxEl.style.top = (r.top + py) + "px";
      boxEl.style.width = "1px";
      boxEl.style.height = "1px";
    });

    canvas.addEventListener("pointermove", function (e) {
      if (!drag) return;
      var box = canvas.getBoundingClientRect();
      var r = drag.rect;
      var px = clamp(e.clientX - box.left - r.left, 0, r.width);
      var py = clamp(e.clientY - box.top - r.top, 0, r.height);
      var cx = px / r.scale;
      var cy = py / r.scale;
      var x = Math.min(drag.startX, cx);
      var y = Math.min(drag.startY, cy);
      var w = Math.abs(cx - drag.startX);
      var h = Math.abs(cy - drag.startY);
      boxEl.style.left = (r.left + x * r.scale) + "px";
      boxEl.style.top = (r.top + y * r.scale) + "px";
      boxEl.style.width = (w * r.scale) + "px";
      boxEl.style.height = (h * r.scale) + "px";
      drag.current = { x: x, y: y, w: w, h: h };
    });

    function endDrag() {
      if (!drag) return;
      var cur = drag.current;
      drag = null;
      if (!cur || cur.w < 2 || cur.h < 2) {
        drawFromInputs();
        return;
      }
      writeInputs(cur.x, cur.y, cur.w, cur.h);
    }
    canvas.addEventListener("pointerup", endDrag);
    canvas.addEventListener("pointercancel", function () { drag = null; drawFromInputs(); });

    [inputX, inputY, inputW, inputH].forEach(function (inp) {
      if (inp) inp.addEventListener("input", drawFromInputs);
    });

    var clearBtn = card.querySelector(".pf-clear-box");
    if (clearBtn) {
      clearBtn.addEventListener("click", function () {
        inputX.value = ""; inputY.value = ""; inputW.value = ""; inputH.value = "";
        boxEl.hidden = true;
      });
    }

    if (img.complete) drawFromInputs();
    else img.addEventListener("load", drawFromInputs);
    window.addEventListener("resize", drawFromInputs);
  });
})();
