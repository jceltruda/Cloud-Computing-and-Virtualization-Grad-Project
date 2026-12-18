/** Tests for the Applications screen. */
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { db } from '@/mocks/db';
import { renderAt } from '@/test/render';
import { ApplicationsPage } from './ApplicationsPage';

describe('ApplicationsPage', () => {
  it('removes a ready job, and undo brings it back', async () => {
    db.signedIn = true;
    const user = userEvent.setup();
    renderAt(<ApplicationsPage />, '/applications');

    await user.click(await screen.findByRole('button', { name: 'Remove Wayne Logistics' }));

    expect(await screen.findByText(/^Removed Wayne Logistics\./)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Wayne Logistics')).not.toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: 'Undo' }));
    expect(await screen.findByText('Wayne Logistics')).toBeInTheDocument();
  });

  it('removes a sent application only after it is confirmed', async () => {
    db.signedIn = true;
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false);
    renderAt(<ApplicationsPage />, '/applications');
    const remove = await screen.findByRole('button', {
      name: 'Remove application to Cyberdyne Systems',
    });

    await user.click(remove);
    expect(db.applications.some((a) => a.company === 'Cyberdyne Systems')).toBe(true);

    confirm.mockReturnValueOnce(true);
    await user.click(remove);
    await waitFor(() => expect(screen.queryByText('Cyberdyne Systems')).not.toBeInTheDocument());
    expect(db.applications.some((a) => a.company === 'Cyberdyne Systems')).toBe(false);
    confirm.mockRestore();
  });
});
