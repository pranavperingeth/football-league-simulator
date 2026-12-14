/* --------------------------------------------------------------------
   eFootball screenshot scanner.
   Runs OCR entirely in the browser (Tesseract.js, loaded on first use
   from a CDN - nothing to install server-side, no new Python deps).
   It only ever PRE-FILLS the normal, always-editable number inputs, so
   a misread is just a wrong number the admin can fix before saving (or
   afterwards, via the "Edit" control on a saved result).
-------------------------------------------------------------------- */
window.EFOOTBALL_SCAN = (function () {
  // Pinned to an exact version (not a floating "@5") so the CDN can't
  // silently serve a newer build with a different dist layout later.
  var CDN_URLS = [
    'https://cdn.jsdelivr.net/npm/tesseract.js@5.0.4/dist/tesseract.min.js',
    'https://unpkg.com/tesseract.js@5.0.4/dist/tesseract.min.js'
  ];
  var tesseractPromise = null;
  var workerPromise = null;
  var ocrQueue = Promise.resolve();

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = src;
      s.onload = function () { resolve(); };
      s.onerror = function () { reject(new Error('script load failed: ' + src)); };
      document.head.appendChild(s);
    });
  }

  function ensureTesseract() {
    if (window.Tesseract) return Promise.resolve();
    if (tesseractPromise) return tesseractPromise;
    tesseractPromise = loadScript(CDN_URLS[0]).catch(function () {
      return loadScript(CDN_URLS[1]); // second CDN as a fallback
    }).catch(function () {
      tesseractPromise = null; // let a later attempt retry rather than stay stuck
      throw new Error('Could not load the OCR engine (are you offline, or is the CDN blocked?)');
    });
    return tesseractPromise;
  }

  // The eFootball result screen renders its score/stat numbers inside
  // solid colour boxes. Tesseract's DEFAULT layout analysis (psm 3)
  // treats those boxes as graphics and throws every number away - only
  // the text labels survive, which is exactly the "stuck at 0-0" bug.
  // Forcing "single uniform block of text" (psm 6) and upscaling the
  // image first fixes this; verified against a real eFootball screenshot.
  function upscale(file, factor) {
    return Promise.resolve().then(function () {
      if (!window.createImageBitmap) return file; // older browser: skip, use original
      return createImageBitmap(file).then(function (bitmap) {
        var canvas = document.createElement('canvas');
        factor = Math.min(factor, 3200 / Math.max(bitmap.width, bitmap.height));
        canvas.width = Math.max(1, Math.round(bitmap.width * factor));
        canvas.height = Math.max(1, Math.round(bitmap.height * factor));
        canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
        bitmap.close();
        return canvas;
      }).catch(function () { return file; });
    });
  }

  function getWorker() {
    if (!workerPromise) {
      workerPromise = ensureTesseract()
        .then(function () { return Tesseract.createWorker('eng'); })
        .then(function (w) {
          return w.setParameters({ tessedit_pageseg_mode: '6' }).then(function () { return w; });
        })
        .catch(function (err) {
          workerPromise = null;
          throw err;
        });
    }
    return workerPromise;
  }

  function resetWorker() {
    var current = workerPromise;
    workerPromise = null;
    if (current) {
      current.then(function (w) {
        try { w.terminate(); } catch (e) {}
      }).catch(function () {});
    }
  }

  function runOCR(file) {
    var job = ocrQueue.then(function () {
      return Promise.all([upscale(file, 2), getWorker()]).then(function (pair) {
        return pair[1].recognize(pair[0]);
      }).catch(function (err) {
        resetWorker();
        throw err;
      });
    });
    ocrQueue = job.catch(function () {});
    return job;
  }

  // [stats key, regex that matches the OCR label, display suffix]
  var STAT_LABELS = [
    ['possession', /possession/i],
    ['shots_on_target', /shots\s*on\s*target/i],
    ['shots', /^shots$/i],
    ['fouls', /fouls/i],
    ['offsides', /offside/i],
    ['corner_kicks', /corner/i],
    ['free_kicks', /free\s*kick/i],
    ['successful_passes', /successful\s*pass/i],
    ['passes', /^passes$/i],
    ['crosses', /crosses/i],
    ['interceptions', /intercept/i],
    ['tackles', /tackles/i],
    ['saves', /saves/i]
  ];

  function parseText(text) {
    var lines = text.split('\n').map(function (l) { return l.replace(/\s+/g, ' ').trim(); }).filter(Boolean);
    var stats = {};
    var statLineIdx = -1;
    lines.forEach(function (line, i) {
      // Not anchored to the start/end of the line on purpose: psm 6 often
      // leaves stray OCR noise glyphs (from background art bleeding into
      // the scan) before/after the real "NUM Label NUM" content, e.g.
      // "Pe 1 Offsides 0 Deve" - the useful part just needs to be FOUND
      // in the line, not be the whole line.
      var m = line.match(/(\d{1,3})\s*%?\s+([A-Za-z][A-Za-z ]{2,}?)\s+(\d{1,3})\s*%?/);
      if (statLineIdx === -1 && /\b(possession|shots?|fouls?|offsides?|corner kicks?|free kicks?|passes|crosses|interceptions?|tackles?|saves?)\b/i.test(line)) statLineIdx = i;
      if (!m) return;
      var label = m[2].trim().toLowerCase();
      for (var k = 0; k < STAT_LABELS.length; k++) {
        if (STAT_LABELS[k][1].test(label) && !stats[STAT_LABELS[k][0]]) {
          stats[STAT_LABELS[k][0]] = [parseInt(m[1], 10), parseInt(m[3], 10)];
          if (statLineIdx === -1) statLineIdx = i;
          break;
        }
      }
    });
    var candidates = [];
    var header = lines.slice(0, statLineIdx === -1 ? lines.length : statLineIdx);
    header.forEach(function (line) {
      if (/penalt|aggregate|\bagg\b|\b\d{1,2}:\d{2}\b|%|\d[/.]\d/i.test(line)) return;
      // A score pair must be adjacent. Ignore shirt numbers and years in
      // the surrounding team names, and reject lines with multiple pairs.
      var explicit = /(?:^|\s)(\d{1,2})\s*[-–—]\s*(\d{1,2})(?=\s|$)/g;
      var pair = explicit.test(line) ? explicit : /(?:^|\s)(\d{1,2})\s+(?:(?:vs\.?|v|a)\s*)?(\d{1,2})(?=\s|$)/gi;
      pair.lastIndex = 0;
      if (pair !== explicit && (line.match(/\b\d{1,2}\b/g) || []).length > 2) return;
      var match;
      while ((match = pair.exec(line))) {
        var key = Number(match[1]) + '-' + Number(match[2]);
        if (!candidates.includes(key)) candidates.push(key);
      }
    });
    var score = candidates.length === 1 ? candidates[0].split('-').map(Number) : null;
    return { score: score, stats: stats };
  }

  // Some screenshots produce one OCR line per scoreboard tile. Use word
  // positions to reconstruct horizontal rows before trying the parser again.
  function parseRecognition(data) {
    var parsed = parseText(data.text || '');
    var rows = [];
    var words = (data.words || []).filter(function (word) { return word.bbox && word.text.trim(); });
    function center(word) { return (word.bbox.y0 + word.bbox.y1) / 2; }
    words.sort(function (a, b) { return center(a) - center(b); });
    words.forEach(function (word) {
      var row = rows[rows.length - 1];
      var height = word.bbox.y1 - word.bbox.y0;
      if (!row || center(word) - row.y > Math.min(height, row.height) * 0.55) {
        row = { y: center(word), height: height, words: [] };
        rows.push(row);
      }
      row.words.push(word);
    });
    var layout = parseText(rows.map(function (row) {
      return row.words.sort(function (a, b) { return a.bbox.x0 - b.bbox.x0; })
        .map(function (word) { return word.text; }).join(' ');
    }).join('\n'));
    if (parsed.score && layout.score && String(parsed.score) !== String(layout.score)) parsed.score = null;
    else if (!parsed.score) parsed.score = layout.score;
    parsed.stats = Object.assign(layout.stats, parsed.stats);
    return parsed;
  }

  function createThumb(url) {
    var img = document.createElement('img');
    img.src = url;
    img.alt = 'Uploaded screenshot preview';
    img.style.maxWidth = '160px';
    img.style.maxHeight = '90px';
    img.style.borderRadius = '6px';
    img.style.display = 'block';
    img.style.marginBottom = '8px';
    return img;
  }

  function renderPreview(container, stats, rawText, ok, thumbUrl) {
    if (!container) return;
    var keys = Object.keys(stats);
    var box = document.createElement('div');
    box.className = 'scan-preview';
    if (thumbUrl) box.appendChild(createThumb(thumbUrl));
    if (keys.length > 0) {
      var heading = document.createElement('strong');
      heading.style.fontSize = '.8rem';
      heading.textContent = 'Also picked up from the screenshot:';
      box.appendChild(heading);
      box.appendChild(document.createElement('br'));
      keys.forEach(function (k, idx) {
        if (idx > 0) box.appendChild(document.createTextNode(' \u00b7 '));
        var item = document.createElement('span');
        item.className = 'muted';
        item.style.fontSize = '.75rem';
        item.textContent = k.replace(/_/g, ' ') + ': ' + stats[k][0] + ' - ' + stats[k][1];
        box.appendChild(item);
      });
      var warn = document.createElement('div');
      warn.className = 'warn';
      warn.style.marginTop = '6px';
      warn.style.fontSize = '.75rem';
      warn.textContent = 'Double-check the score fields above - OCR can misread digits.';
      box.appendChild(warn);
    } else if (!ok) {
      var empty = document.createElement('span');
      empty.className = 'muted';
      empty.style.fontSize = '.78rem';
      empty.textContent = 'No score or stats recognized from that image.';
      box.appendChild(empty);
    }
    if (rawText) {
      var details = document.createElement('details');
      details.style.marginTop = '8px';
      var summary = document.createElement('summary');
      summary.style.fontSize = '.72rem';
      summary.style.cursor = 'pointer';
      summary.style.color = 'var(--muted)';
      summary.textContent = 'Show recognized text (for troubleshooting)';
      var pre = document.createElement('pre');
      pre.style.whiteSpace = 'pre-wrap';
      pre.style.fontSize = '.7rem';
      pre.style.margin = '6px 0 0';
      pre.style.color = 'var(--muted)';
      pre.textContent = rawText;
      details.appendChild(summary);
      details.appendChild(pre);
      box.appendChild(details);
    }
    container.replaceChildren(box);
  }

  function renderErrorPreview(container, thumbUrl, msg) {
    if (!container) return;
    var box = document.createElement('div');
    box.className = 'scan-preview';
    if (thumbUrl) box.appendChild(createThumb(thumbUrl));
    var warn = document.createElement('span');
    warn.className = 'warn';
    warn.style.fontSize = '.78rem';
    warn.textContent = 'OCR step failed: ' + msg;
    box.appendChild(warn);
    container.replaceChildren(box);
  }

  function setStatus(widget, text) {
    if (!widget) return;
    var status = widget.querySelector('.scan-status');
    if (!status) {
      status = document.createElement('span');
      status.className = 'scan-status';
      widget.appendChild(status);
    }
    status.textContent = text;
  }

  function fmtSize(bytes) {
    return bytes > 1024 * 1024
      ? (bytes / (1024 * 1024)).toFixed(1) + ' MB'
      : Math.round(bytes / 1024) + ' KB';
  }

  function setCompactStatus(label, text) {
    if (!label) return;
    var span = label.parentNode && label.parentNode.querySelector('.fx-scan-status');
    if (!span) {
      span = document.createElement('span');
      span.className = 'fx-scan-status muted';
      label.insertAdjacentElement('afterend', span);
    }
    span.textContent = text;
  }

  function handle(inputEl) {
    var file = inputEl.files && inputEl.files[0];
    inputEl.value = '';
    var form = inputEl.closest('form');
    var widget = inputEl.closest('.scan-widget');
    var compact = inputEl.closest('.fx-scan'); // tight inline fixture row
    var label = compact || (widget ? widget.querySelector('.scan-btn') : null);


    // --- Step 1: confirm a file was actually picked, before anything else.
    // This is deliberately separate from the OCR outcome below, so it's
    // obvious whether the problem is "no file reached the browser" (e.g.
    // the file picker was cancelled, or this onchange never fired) versus
    // "the file arrived but OCR failed on it".
    if (!file) {
      if (widget) setStatus(widget, '⚠️ No image was selected.');
      else setCompactStatus(label, 'No image selected');
      return;
    }
    if (!form) {
      if (widget) setStatus(widget, '⚠️ Internal error: could not find the form for this upload.');
      return;
    }
    if (file.type && file.type.indexOf('image/') !== 0) {
      if (widget) setStatus(widget, '⚠️ "' + file.name + '" is not an image file (' + (file.type || 'unknown type') + ').');
      else setCompactStatus(label, 'Not an image file');
      return;
    }

    var scan = {};
    form.activeScan = scan;
    var previousStats = form.querySelector('input[name=stats_json]');
    if (previousStats) previousStats.value = '';
    var previousScore = form.scannedScore;
    if (previousScore) {
      ['home_goals', 'away_goals'].forEach(function (name, index) {
        var field = form.elements.namedItem(name);
        if (field && field.value === String(previousScore[index])) field.value = '';
      });
      form.scannedScore = null;
    }
    var uploadedMsg = '📎 Image uploaded: ' + file.name + ' (' + fmtSize(file.size) + ')';
    var area = null;
    var thumbUrl = null;
    if (form.previewObjectUrl && window.URL && URL.revokeObjectURL) {
      URL.revokeObjectURL(form.previewObjectUrl);
      form.previewObjectUrl = null;
    }
    if (widget) {
      setStatus(widget, uploadedMsg + ' — loading OCR engine…');
      area = form.querySelector('.scan-result-area');
      if (!area) {
        area = document.createElement('div');
        area.className = 'scan-result-area';
        widget.insertAdjacentElement('afterend', area);
      }
      if (window.URL && URL.createObjectURL) {
        thumbUrl = URL.createObjectURL(file);
        form.previewObjectUrl = thumbUrl;
        var previewBox = document.createElement('div');
        previewBox.className = 'scan-preview';
        previewBox.appendChild(createThumb(thumbUrl));
        area.replaceChildren(previewBox);
      }
    } else {
      setCompactStatus(label, 'Reading screenshot…');
    }

    runOCR(file)
      .then(function (result) {
        if (form.activeScan !== scan) return;
        var rawText = (result && result.data && result.data.text) || '';
        var parsed = parseRecognition(result.data);
        var hg = form.querySelector('[name=home_goals]');
        var ag = form.querySelector('[name=away_goals]');
        var ok = false;
        if (parsed.score && hg && ag) {
          hg.value = parsed.score[0];
          ag.value = parsed.score[1];
          form.scannedScore = parsed.score;
          ok = true;
        }
        var hidden = form.querySelector('input[name=stats_json]');
        if (!hidden) {
          hidden = document.createElement('input');
          hidden.type = 'hidden';
          hidden.name = 'stats_json';
          form.appendChild(hidden);
        }
        if (Object.keys(parsed.stats).length) hidden.value = JSON.stringify(parsed.stats);

        if (widget) {
          setStatus(widget, uploadedMsg + ' — ' + (ok ? '✅ score auto-filled, please double-check it!' : '⚠️ could not read a score - enter it manually.'));
          renderPreview(area, parsed.stats, rawText, ok, thumbUrl);
        } else if (label) {
          setCompactStatus(label, ok ? 'Score read OK' : 'Could not read score');
        }
      })
      .catch(function (err) {
        if (form.activeScan !== scan) return;
        var msg = err && err.message ? err.message : 'unknown error';
        if (widget) {
          setStatus(widget, uploadedMsg + ' — ⚠️ scan failed (' + msg + '). Enter the score manually.');
          renderErrorPreview(area, thumbUrl, msg);
        } else if (label) {
          setCompactStatus(label, 'Scan failed: ' + msg);
        }
        console.error('EFOOTBALL_SCAN failed:', err);
      });
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('change', function (event) {
      if (event.target && event.target.matches && event.target.matches('input[data-scan]')) {
        handle(event.target);
      }
    });
  }

  return { handle: handle, parseRecognition: parseRecognition };
})();
