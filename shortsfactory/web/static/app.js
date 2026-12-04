// Petits comportements sans dépendance (la politique de sécurité interdit les scripts en ligne).
(function () {
  "use strict";

  // Confirmation avant une action sensible : <form data-confirm="…"> ou <button data-confirm="…">
  document.addEventListener("submit", function (e) {
    var msg = e.target.dataset && e.target.dataset.confirm;
    if (msg && !window.confirm(msg)) e.preventDefault();
  });
  document.addEventListener("click", function (e) {
    var b = e.target.closest("button[data-confirm],input[data-confirm]");
    if (b && !b.form.dataset.confirm && !window.confirm(b.dataset.confirm)) e.preventDefault();
  });

  // « Tout sélectionner » (liste de vidéos)
  document.addEventListener("change", function (e) {
    var t = e.target;
    if (t.matches("[data-toggle-all]")) {
      document.querySelectorAll("input[name=ids]").forEach(function (c) { c.checked = t.checked; });
    }
    // Choix d'une voix ElevenLabs : remplit le champ d'identifiant (shift = ajoute à la liste)
    if (t.matches("select.voice-pick")) {
      var input = document.getElementById(t.dataset.target);
      if (input && t.value) input.value = t.value;
    }
  });

  var audio = null;
  document.addEventListener("click", function (e) {
    var play = e.target.closest("[data-voice-play]");
    if (play) {
      var sel = document.getElementById(play.dataset.voicePlay);
      var opt = sel && sel.selectedOptions[0];
      var url = opt && opt.dataset.preview;
      if (!url) return;
      if (audio) audio.pause();
      audio = new Audio(url);
      audio.play().catch(function () {});
    }
    var add = e.target.closest("[data-voice-add]");
    if (add) {
      var s = document.getElementById(add.dataset.voiceAdd);
      var inp = document.getElementById(s.dataset.target);
      if (s.value && inp.value.split(",").map(function (x) { return x.trim(); }).indexOf(s.value) === -1) {
        inp.value = inp.value.trim() ? inp.value.trim() + "," + s.value : s.value;
      }
    }
  });

  // Les requêtes htmx qui échouent (session expirée, erreur serveur) ne doivent pas rester muettes
  document.body && document.body.addEventListener("htmx:responseError", function (e) {
    if (e.detail.xhr.status === 401) window.location.href = "/login";
  });
})();
