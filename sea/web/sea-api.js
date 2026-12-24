// Cliente de la API de SEA: sesión (Cognito) y datos. Uso y campos: API.md
(() => {
  const KEY = 'sea-session', WAIT = 'sea-signup';
  let conf = null;
  const fail = (message, status, code, more) => Object.assign(new Error(message), {status, code, ...more});
  const read = k => { try { return JSON.parse(localStorage.getItem(k)) } catch { return null } };
  const write = (k, v) => { try { v ? localStorage.setItem(k, JSON.stringify(v)) : localStorage.removeItem(k) } catch {} };
  const net = async (url, opt) => {
    try { return await fetch(url, opt) } catch { throw fail('There is no connection. Please try again.', 0, 'offline') }
  };

  const ready = (async () => {
    if (!/^https?:$/.test(location.protocol)) return false;
    try {
      const r = await fetch('/api/config', {signal: AbortSignal.timeout(6000)});
      if (!r.ok || !/json/.test(r.headers.get('content-type'))) return false;
      conf = await r.json();
      Object.assign(SEA.features, conf.features);
      SEA.clubs = conf.clubs;
      return true;
    } catch { return false }
  })();

  const TEXT = {
    NotAuthorizedException: 'The email or the password is not right.',
    UserNotFoundException: 'The email or the password is not right.',
    UsernameExistsException: 'There is already an account with that email. Sign in instead.',
    CodeMismatchException: 'That code is not right.',
    ExpiredCodeException: 'That code has expired. Ask for a new one.',
    InvalidPasswordException: 'Use a password with at least 8 characters.',
    LimitExceededException: 'Too many attempts. Please try again later.',
    TooManyRequestsException: 'Too many attempts. Please try again later.',
    TooManyFailedAttemptsException: 'Too many attempts. Please try again later.',
    UserNotConfirmedException: 'Please confirm your email first.',
    CodeDeliveryFailureException: 'We could not send the email. Please check the address.'
  };
  const cognito = async (action, body) => {
    if (!await ready) throw fail('This is a preview, so accounts are not available here.', 0, 'preview');
    const r = await net(`https://cognito-idp.${conf.auth.region}.amazonaws.com/`, {
      method: 'POST', body: JSON.stringify({ClientId: conf.auth.clientId, ...body}),
      headers: {'content-type': 'application/x-amz-json-1.1', 'x-amz-target': `AWSCognitoIdentityProviderService.${action}`}
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok) return d;
    const code = String(d.__type || '').split('#').pop();
    throw fail(TEXT[code] || 'Something went wrong. Please try again.', r.status, code);
  };
  const keep = (a, old) => write(KEY, {id: a.IdToken, access: a.AccessToken, refresh: a.RefreshToken || old?.refresh, until: Date.now() + (a.ExpiresIn - 60) * 1000});
  let renewing = null;
  const token = async () => {
    const x = read(KEY);
    if (!x) throw fail('Please sign in.', 401, 'signed_out');
    if (x.until > Date.now()) return x.id;
    renewing ||= cognito('InitiateAuth', {AuthFlow: 'REFRESH_TOKEN_AUTH', AuthParameters: {REFRESH_TOKEN: x.refresh}})
      .then(r => keep(r.AuthenticationResult, x))
      .catch(e => { if (e.code === 'NotAuthorizedException') { write(KEY); throw fail('Please sign in again.', 401, 'signed_out') } throw e })
      .finally(() => { renewing = null });
    await renewing;
    return read(KEY).id;
  };

  const call = async (method, path, body, open) => {
    if (!await ready) throw fail('This is a preview, so nothing was sent or saved.', 0, 'preview');
    const headers = body ? {'content-type': 'application/json'} : {};
    if (!open) headers.authorization = await token();
    const r = await net('/api' + path, {method, headers, body: body && JSON.stringify(body)});
    const d = await r.json().catch(() => ({}));
    if (r.ok) return d;
    if (r.status === 401) { write(KEY); throw fail('Please sign in again.', 401, 'signed_out') }
    throw fail(d.error || 'Something went wrong. Please try again.', r.status, d.code, {url: d.url});
  };
  const q = encodeURIComponent, mail = e => String(e).trim().toLowerCase();
  const links = ics => {
    const cal = ics.replace(/^https?:/, 'webcal:');
    return {ics, apple: cal, google: 'https://calendar.google.com/calendar/r?cid=' + q(cal)};
  };

  // Las fotos se recortan a 800 px y se guardan de nuevo: pesan menos y pierden la ubicación
  const shrink = async file => {
    let img;
    try { img = await createImageBitmap(file) } catch { throw fail('Use a JPG, PNG or WebP photo.', 400, 'bad_photo') }
    const k = Math.min(1, 800 / Math.min(img.width, img.height)), c = document.createElement('canvas');
    c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
    c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
    return new Promise((ok, no) => c.toBlob(b => b ? ok(b) : no(fail('Use a JPG, PNG or WebP photo.', 400, 'bad_photo')), 'image/jpeg', .86));
  };

  const SEA = window.SEA = {
    ready, features: {}, clubs: [],
    // Web pública
    sendForm: (kind, data) => call('POST', '/forms', {kind, ...data}, true),
    subscribe: (email, o = {}) => call('POST', '/newsletter', {email, ...o}, true),
    events: async () => (await call('GET', '/events', null, true)).events,
    calendarLinks: club => links(location.origin + '/api/calendar.ics' + (club ? '?club=' + q(club) : '')),
    // Cuenta
    signedIn: () => !!read(KEY),
    signUp: async ({email, password, name, ...rest}) => {
      if (rest.consent !== true) throw fail('Please accept the use of your details first.', 400, 'consent');
      const r = await cognito('SignUp', {Username: mail(email), Password: password, UserAttributes: [{Name: 'email', Value: mail(email)}]});
      write(WAIT, {email: mail(email), name, ...rest});
      return {confirmed: r.UserConfirmed};
    },
    confirm: (email, code) => cognito('ConfirmSignUp', {Username: mail(email), ConfirmationCode: String(code).trim()}).then(() => {}),
    resend: email => cognito('ResendConfirmationCode', {Username: mail(email)}).then(() => {}),
    signIn: async (email, password) => {
      const r = await cognito('InitiateAuth', {AuthFlow: 'USER_PASSWORD_AUTH', AuthParameters: {USERNAME: mail(email), PASSWORD: password}});
      if (!r.AuthenticationResult) throw fail('Please set a new password with "Forgot password".', 400, r.ChallengeName);
      keep(r.AuthenticationResult);
      const w = read(WAIT);
      let me = await SEA.me();
      if (!me.complete && w?.email === mail(email)) { try { me = await SEA.setup(w) } catch {} }
      if (me.complete) write(WAIT);
      return me;
    },
    signOut: async () => {
      const x = read(KEY);
      write(KEY);
      if (x?.refresh) await cognito('RevokeToken', {Token: x.refresh}).catch(() => {});
    },
    forgot: email => cognito('ForgotPassword', {Username: mail(email)}).then(() => {}),
    reset: (email, code, password) => cognito('ConfirmForgotPassword', {Username: mail(email), ConfirmationCode: String(code).trim(), Password: password}).then(() => {}),
    // Miembro
    me: () => call('GET', '/me'),
    setup: d => call('POST', '/me/setup', d),
    saveMe: d => call('PUT', '/me', d),
    uploadPhoto: async file => {
      const img = await shrink(file), p = await call('POST', '/me/photo', {type: 'image/jpeg'}), f = new FormData();
      Object.entries(p.fields).forEach(([k, v]) => f.append(k, v));
      f.append('file', img);
      if (!(await net(p.url, {method: 'POST', body: f})).ok) throw fail('The photo could not be uploaded. Please try again.', 502, 'bad_photo');
      return SEA.saveMe({photo: p.photo});
    },
    register: id => call('POST', `/events/${q(id)}/register`),
    confirmPayment: session => call('POST', '/me/payments', {session}),
    tickets: async () => (await call('GET', '/me/tickets')).tickets,
    cancel: id => call('DELETE', `/me/tickets/${q(id)}`),
    wallet: (id, kind) => call('GET', `/me/tickets/${q(id)}/wallet/${kind}`),
    submission: async id => (await call('GET', `/events/${q(id)}/submission`)).submission,
    submit: (id, d) => call('PUT', `/events/${q(id)}/submission`, d),
    myCalendar: async () => links((await call('GET', '/me/calendar')).url),
    exportMe: () => call('GET', '/me/export'),
    deleteMe: async () => { await call('DELETE', '/me'); write(KEY) },
    // Administración
    members: async club => (await call('GET', `/clubs/${q(club)}/members`)).members,
    whatsapp: (m, text = '') => m.phone ? `https://wa.me/${m.phone.replace(/\D/g, '')}${text ? '?text=' + q(text) : ''}` : '',
    sheet: club => call('POST', `/clubs/${q(club)}/export`),
    resetSheet: club => call('DELETE', `/clubs/${q(club)}/export`),
    setLuma: (club, url) => call('PUT', `/clubs/${q(club)}/luma`, {url}),
    saveEvent: ev => ev.id ? call('PUT', `/events/${q(ev.id)}`, ev) : call('POST', '/events', ev),
    deleteEvent: id => call('DELETE', `/events/${q(id)}`),
    managed: async () => (await call('GET', '/me/managed')).events,
    eventAdmin: id => call('GET', `/events/${q(id)}/admin`),
    checkIn: (qr, o = {}) => call('POST', '/checkin', {qr, ...o}),
    setTicket: (id, status) => call('PUT', `/tickets/${q(id)}`, {status}),
    setEventAdmin: (id, email, on) => call('POST', `/events/${q(id)}/admins`, {email, on}),
    importPeople: (id, text) => call('POST', `/events/${q(id)}/import`, {text}),
    notifyEvent: (id, d) => call('POST', `/events/${q(id)}/notify`, d),
    forms: async kind => (await call('GET', '/admin/forms?kind=' + q(kind))).forms,
    setRole: (email, role, club) => call('POST', '/admin/roles', {email, role, club}),
    sendNewsletter: d => call('POST', '/admin/newsletter', d),
    talent: async () => (await call('GET', '/talent')).members
  };
})();
