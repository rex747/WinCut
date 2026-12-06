(() => {
  const track = document.getElementById('reviewTrack');
  if (!track) return;
  let index = 0;
  const cards = [...track.children];
  const visible = () => window.innerWidth <= 800 ? 1 : 3;
  const move = (delta) => {
    const max = Math.max(0, cards.length - visible());
    index = Math.min(max, Math.max(0, index + delta));
    const gap = 18;
    const width = cards[0].getBoundingClientRect().width + gap;
    track.style.transform = `translateX(${-index * width}px)`;
  };
  document.getElementById('prev').addEventListener('click', () => move(-1));
  document.getElementById('next').addEventListener('click', () => move(1));
  window.addEventListener('resize', () => move(0));
})();
