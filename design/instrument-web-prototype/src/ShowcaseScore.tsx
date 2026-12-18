import { createRoot } from 'react-dom/client';
import { Score } from './components/Score';
import { ArtworkThumb } from './components/ArtworkThumb';
import { scoreSectionLabel } from './components/scoreLayout';
import type { ScoreModel } from './presentation/model';

const artwork = document.getElementById('artwork');
if (artwork) createRoot(artwork).render(<ArtworkThumb artworkUrl={null} idle={false} />);

const element = document.getElementById('score');
if (element) {
  const root = createRoot(element);
  const seek = (value: number) => window.dispatchEvent(new CustomEvent('showcase-seek', { detail: value }));
  let sourceSections: ScoreModel['sections'] | undefined;
  let sections: ScoreModel['sections'] = [];
  const render = (model: ScoreModel) => {
    if (sourceSections !== model.sections) {
      sourceSections = model.sections;
      sections = sourceSections.map(section => ({ ...section, name: scoreSectionLabel(section.name) }));
    }
    root.render(<Score studio model={{ ...model, sections }} onSeek={seek} />);
  };
  render({ duration: null, position: null, section: '', sections: [], events: [], envelope: null, available: false });
  window.addEventListener('showcase-score', event => render((event as CustomEvent<ScoreModel>).detail));
}
