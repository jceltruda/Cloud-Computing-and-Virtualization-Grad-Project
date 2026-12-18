/** Removing ready jobs and sent applications, so their postings can be applied to again. */
import type { Application, Job } from '@/api/types';
import { useDeleteApplication, useRestoreJob, useSkipJob } from '@/api/queries';
import { useToast } from '@/app/providers/toast';

/** `removeReady` skips a ready job, with Undo; `removeApplication` deletes one after a confirm. */
export function useRemove() {
  const notify = useToast();
  const skip = useSkipJob();
  const restore = useRestoreJob();
  const remove = useDeleteApplication();

  const removeReady = (job: Job) =>
    skip.mutate(job.id, {
      onSuccess: () =>
        notify(`Removed ${job.company}. You can apply to it again from the job board.`, {
          undo: () => restore.mutate(job.id),
        }),
      onError: (error) => notify(`Couldn’t remove ${job.company}. ${error.message}`),
    });

  const removeApplication = (application: Application) => {
    const question =
      `Remove your application to ${application.company}? Its details and screenshot are ` +
      'deleted and you can apply again. Your Answer bank is kept.';
    if (!window.confirm(question)) return;
    remove.mutate(application.id, {
      onSuccess: () =>
        notify(`Removed ${application.company}. You can apply to it again from the job board.`),
      onError: (error) => notify(`Couldn’t remove ${application.company}. ${error.message}`),
    });
  };

  return { removeReady, removeApplication };
}
