// Booking page: live price quote, service list per vehicle, map pin and "use my location".
(function () {
  var form = document.getElementById('bookform'), qbody = document.querySelector('.qbody'), go = document.getElementById('go');
  var lat = document.getElementById('lat'), lng = document.getElementById('lng'), area = document.getElementById('area');
  var tk = function (n) { return '৳' + Number(n).toLocaleString('en-IN'); };
  var map = null, pin = null;

  function vehicle() { var c = form.querySelector('input[name=vehicle]:checked'); return c ? c.value : 'bike'; }

  function refreshServices() {
    var v = vehicle(), first = null;
    form.querySelectorAll('.svc label').forEach(function (l) {
      var p = l.dataset[v], inp = l.querySelector('input');
      l.classList.toggle('na', !p);
      l.querySelector('.p').textContent = p ? tk(p) : '';
      if (!p && inp.checked) inp.checked = false;
      if (p && !first) first = inp;
    });
    if (!form.querySelector('input[name=service]:checked') && first) first.checked = true;
  }

  var timer = null;
  function requote() { clearTimeout(timer); timer = setTimeout(doQuote, 250); }
  function doQuote() {
    var s = form.querySelector('input[name=service]:checked');
    var body = { vehicle: vehicle(), service: s && s.value, area: area.value, lat: lat.value, lng: lng.value,
      phone: form.phone.value, code: form.code.value };
    fetch('/api/quote', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) { return r.json(); }).then(render).catch(function () {});
  }
  function line(label, val, cls) { return '<div class="ql ' + (cls || '') + '"><span>' + label + '</span><span>' + val + '</span></div>'; }
  function render(d) {
    if (!d.ok) { qbody.innerHTML = '<p class="qnote">' + d.error + '</p>'; go.disabled = true; return; }
    var h = line(d.service, tk(d.labour));
    if (d.travel) h += line('Travel over 5 km (' + d.km + ' km)', tk(d.travel));
    if (d.night) h += line('Night service, 10 pm–6 am', tk(d.night));
    if (d.discount) h += line(d.note, '−' + tk(d.discount), 'disc');
    h += line('Total labour', tk(d.total), 'tot');
    if (!d.discount && d.note) h += '<p class="qnote">' + d.note + '</p>';
    if (d.pass) h += '<p class="qeta">Rider Pass: no night charge</p>';
    h += d.available ? '<p class="qeta">' + d.available + ' mechanic' + (d.available > 1 ? 's' : '') + ' free nearby · about ' + d.eta + ' min away</p>'
                     : '<p class="qnote">All nearby mechanics are busy. Book anyway and we will send the next free one.</p>';
    qbody.innerHTML = h; go.disabled = false;
  }

  function setPin(la, lo, fly) {
    lat.value = la.toFixed(6); lng.value = lo.toFixed(6);
    if (map) { pin.setLatLng([la, lo]); if (fly) map.setView([la, lo], 15); }
    requote();
  }
  function nearestArea(la, lo) {
    var best = null, bd = 1e9;
    Object.keys(window.AREAS).forEach(function (k) {
      var a = window.AREAS[k]; if (!a[2]) return;
      var d = Math.pow(a[0] - la, 2) + Math.pow(a[1] - lo, 2); if (d < bd) { bd = d; best = k; }
    });
    return best;
  }

  if (window.L) {
    var a0 = window.AREAS[area.value];
    map = L.map('map', { scrollWheelZoom: false }).setView([a0[0], a0[1]], 14);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19, attribution: '© OpenStreetMap' }).addTo(map);
    pin = L.marker([a0[0], a0[1]], { draggable: true }).addTo(map);
    pin.on('dragend', function () { var p = pin.getLatLng(); setPin(p.lat, p.lng); });
    map.on('click', function (e) { setPin(e.latlng.lat, e.latlng.lng); });
  } else {
    document.getElementById('map').style.display = 'none';
  }

  area.addEventListener('change', function () {
    var a = window.AREAS[area.value]; lat.value = ''; lng.value = '';
    if (map) { map.setView([a[0], a[1]], 14); pin.setLatLng([a[0], a[1]]); }
    requote();
  });
  document.getElementById('locate').addEventListener('click', function () {
    var b = this;
    if (!navigator.geolocation) { alert('Location is not available on this device. Drag the pin instead.'); return; }
    b.textContent = 'Finding you…';
    navigator.geolocation.getCurrentPosition(function (p) {
      var na = nearestArea(p.coords.latitude, p.coords.longitude); if (na) area.value = na;
      setPin(p.coords.latitude, p.coords.longitude, true); b.textContent = '📍 Location set';
    }, function () { b.textContent = '📍 Use my location'; alert('Could not get your location. Choose your area and drag the pin.'); },
    { enableHighAccuracy: true, timeout: 10000 });
  });

  form.addEventListener('change', function (e) { if (e.target.name === 'vehicle') refreshServices(); requote(); });
  form.phone.addEventListener('input', requote);
  form.code.addEventListener('input', requote);
  form.addEventListener('submit', function () { go.disabled = true; go.textContent = 'Booking…'; });
  refreshServices();
  doQuote();
})();
