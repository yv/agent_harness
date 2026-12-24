export interface User { id: number; name: string }

export class UserStore {
  private users: User[] = [];
  add(user: User): void {
    this.users.push(user);
  }
}

export function findUser(store: UserStore, id: number): User | undefined {
  return undefined;
}

export const greet = (u: User) => `hi ${u.name}`;
