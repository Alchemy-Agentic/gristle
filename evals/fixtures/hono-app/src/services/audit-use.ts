import { LoginAudit } from './audit';

export class AdminAudit extends LoginAudit {
  // Inherited two levels up, from another file.
  onElevate(user: string): string {
    return this.record(`elevate:${user}`);
  }
}

export function getAudit(): LoginAudit {
  return new LoginAudit();
}

// A call on another call's result, reaching a method two classes up.
export function auditViaFactory(user: string): string {
  return getAudit().record(user);
}
