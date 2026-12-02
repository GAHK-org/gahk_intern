// Posts the login token to webmail as soon as the page has loaded (templates/mailboxes/handoff.html).
// The page must not stay on screen or in history: the token in it is single-use and expires in a
// minute, so going back to it only shows webmail's "token used" message.
document.addEventListener("DOMContentLoaded", function () {
  var form = document.getElementById("webmail-handoff");
  if (form) form.submit();
});
