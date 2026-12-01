import express from 'express';
import session from 'express-session';
import passport from 'passport';

// Session loaders: they read a session when the request has one and reject nothing,
// so they do not make the routes below authenticated.
const server = express();
server.use(session({ secret: 'fixture', resave: false, saveUninitialized: false }));
server.use(passport.initialize());
server.use(passport.session());

server.get('/pages/about', (req, res) => {
  res.send('about');
});

// passport.authenticate rejects a request without a valid token.
server.get('/account', passport.authenticate('jwt', { session: false }), (req, res) => {
  res.json(req.user);
});

// Handlers in arrays, as Express allows: a middleware and a handler, and a middleware
// with an inline handler. Both are guarded.
function requireLogin(req: express.Request, res: express.Response, next: express.NextFunction) {
  if (!req.headers.authorization) return res.status(401).end();
  next();
}

function listNotes(req: express.Request, res: express.Response) {
  res.json([]);
}

server.get('/notes', [requireLogin, listNotes]);
server.post('/notes', [requireLogin, (req: express.Request, res: express.Response) => res.status(201).end()]);

export default server;
