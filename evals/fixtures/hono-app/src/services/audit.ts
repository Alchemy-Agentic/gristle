export class BaseAudit {
  record(event: string): string {
    return event;
  }
}

// `this.record(...)` is defined on the base class, in this file.
export class LoginAudit extends BaseAudit {
  onLogin(user: string): string {
    return this.record(`login:${user}`);
  }
}
