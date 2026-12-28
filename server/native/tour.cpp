// The best tour through a set of regions: which places, in what order, how many nights in each.
//
// A state is (regions ticked off, place, nights slept there so far) on a given day. Days only move
// forward, so one sweep over the calendar covers every order, stay length and repeat visit.
// tour.py holds the same search in plain Python; tests/test_offline.py compares the two.
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <limits>
#include <mutex>
#include <thread>
#include <vector>

#ifdef _WIN32
#define API extern "C" __declspec(dllexport)
#else
#define API extern "C"
#endif

// Mirrored field by field in tour.py. Money is in cents. Day 0 is the first day of the window.
// Place number `places` stands for the start and `places + 1` for the end of the tour.
struct Problem {
    int32_t regions, places, days, moves, trips, starts, tickets;
    int32_t shortest, longest, anywhere;    // tour length in days; may it end at any place?
    const int32_t* bits;                    // per place: the regions it ticks off
    const int32_t* least;                   // per place: fewest nights, at least 1
    const int32_t* most;                    // per place: most nights
    const int32_t* bed;                     // places x days: price of the night after that day
    const int32_t* move;                    // moves x 6: day, from, to, nights on board, cents, minutes
    const int32_t* trip;                    // trips x 4: base, regions, cents, minutes
    const int32_t* start;                   // starts x 2: day, first place if a return ticket fixes it
    const int32_t* ticket;                  // tickets x 5: start, last place, day back, cents, minutes
};

namespace {

constexpr int64_t NONE = std::numeric_limits<int64_t>::max() / 4;

struct Ride { int32_t to, nights, index; int64_t weight; };
struct Outing { int32_t bits, index; int64_t weight; };
struct Before { int32_t mask, action; };    // action: nights slept there * 2^24 + (0 stay, 1 + trip, or move)
struct Goal { int64_t weight = NONE; int32_t start = -1, day = 0, mask = 0, place = 0, nights = 0, move = -1, ticket = -1; };

class Search {
public:
    Search(const Problem& problem, int64_t per_cent, int64_t per_minute)
        : p(problem), masks(1 << p.regions), span(1 + *std::max_element(p.most, p.most + p.places)),
          layer(size_t(masks) * p.places * span), rides(size_t(p.days) * (p.places + 1)), outings(p.places),
          beds(size_t(p.places) * p.days), back(p.tickets) {
        for (int i = 0; i < p.moves; ++i) {
            const int32_t* m = p.move + 6 * i;
            Ride ride{m[2], m[3], i, m[4] * per_cent + m[5] * per_minute};
            auto& list = rides[size_t(m[0]) * (p.places + 1) + m[1]];
            auto same = std::find_if(list.begin(), list.end(),
                                     [&](const Ride& r) { return r.to == ride.to && r.nights == ride.nights; });
            if (same == list.end()) list.push_back(ride);
            else if (ride.weight < same->weight) *same = ride;
        }
        for (int i = 0; i < p.trips; ++i) {
            const int32_t* t = p.trip + 4 * i;
            outings[t[0]].push_back({t[1], i, t[2] * per_cent + t[3] * per_minute});
        }
        for (size_t i = 0; i < beds.size(); ++i) beds[i] = p.bed[i] * per_cent;
        for (int i = 0; i < p.tickets; ++i) back[i] = p.ticket[5 * i + 3] * per_cent + p.ticket[5 * i + 4] * per_minute;
    }

    size_t trail_size() const { return layer * (p.longest + 1); }

    // One start day. With a trail it also records how every state was reached.
    Goal sweep(int start, std::atomic<int64_t>& bound, std::vector<int64_t>& today,
               std::vector<int64_t>& tomorrow, std::vector<Before>* trail) const {
        const int first = p.start[2 * start], forced = p.start[2 * start + 1], full = masks - 1;
        today.assign(layer, NONE);
        tomorrow.assign(layer, NONE);
        Goal goal;
        goal.start = start;
        auto reach = [&](bool later, int day, size_t state, int64_t weight, int32_t mask, int32_t action) {
            int64_t& best = (later ? tomorrow : today)[state];
            if (weight >= best) return;
            best = weight;
            if (trail) (*trail)[layer * (day + later) + state] = {mask, action};
        };
        auto finish = [&](int64_t weight, int day, int mask, int place, int nights, int move, int ticket) {
            if (weight >= goal.weight) return;
            goal = {weight, start, day, mask, place, nights, move, ticket};
            for (int64_t seen = bound; weight < seen && !bound.compare_exchange_weak(seen, weight);) {}
        };
        if (forced >= 0) reach(false, 0, at(p.bits[forced], forced, 0), 0, -1, 0);
        else for (const Ride& r : rides[size_t(first) * (p.places + 1) + p.places])
            if (r.to < p.places) reach(r.nights, 0, at(p.bits[r.to], r.to, 0), r.weight, -1, r.index);

        for (int day = 0; day < p.longest && first + day < p.days; ++day) {
            const int date = first + day;
            const bool long_enough = day + 1 >= p.shortest;
            for (int mask = 0; mask < masks; ++mask) for (int place = 0; place < p.places; ++place) {
                int64_t weight = NONE;
                int nights = 0;
                for (int n = p.least[place]; n <= p.most[place]; ++n)
                    if (today[at(mask, place, n)] < weight) weight = today[at(mask, place, n)], nights = n;
                if (weight >= NONE || weight > bound.load(std::memory_order_relaxed)) continue;
                if (mask == full && long_enough) {
                    if (p.anywhere && forced < 0) finish(weight, day, mask, place, nights, -1, -1);
                    for (int i = 0; i < p.tickets; ++i) {
                        const int32_t* t = p.ticket + 5 * i;
                        if (t[0] == start && t[1] == place && t[2] == date)
                            finish(weight + back[i], day, mask, place, nights, -1, i);
                    }
                }
                for (const Ride& r : rides[size_t(date) * (p.places + 1) + place]) {
                    if (r.to < p.places) {
                        reach(r.nights, day, at(mask | p.bits[r.to], r.to, 0), weight + r.weight, mask, nights << 24 | r.index);
                    } else if (mask == full && forced < 0 && day + r.nights + 1 >= p.shortest
                               && day + r.nights + 1 <= p.longest && date + r.nights < p.days) {
                        finish(weight + r.weight, day, mask, place, nights, r.index, -1);
                    }
                }
            }
            if (day + 1 == p.longest || date + 1 == p.days) break;
            for (int mask = 0; mask < masks; ++mask) for (int place = 0; place < p.places; ++place)
                for (int n = 0; n < p.most[place]; ++n) {
                    int64_t weight = today[at(mask, place, n)];
                    if (weight >= NONE || weight > bound.load(std::memory_order_relaxed)) continue;
                    weight += beds[size_t(place) * p.days + date];
                    reach(true, day, at(mask, place, n + 1), weight, mask, n << 24);
                    if (n) for (const Outing& o : outings[place])   // a day trip needs a night before and after
                        reach(true, day, at(mask | o.bits, place, n + 1), weight + o.weight, mask, n << 24 | (o.index + 1));
                }
            std::swap(today, tomorrow);
            std::fill(tomorrow.begin(), tomorrow.end(), NONE);
        }
        return goal;
    }

    // Steps in travel order as (kind, index): 0 = move, 1 = night (index of the day trip made that day, or -1).
    int32_t trace(const Goal& goal, const std::vector<Before>& trail, int32_t* steps) const {
        std::vector<std::pair<int32_t, int32_t>> path;
        if (goal.move >= 0) path.push_back({0, goal.move});
        int day = goal.day, mask = goal.mask, place = goal.place, nights = goal.nights;
        for (;;) {
            const Before b = trail[layer * day + at(mask, place, nights)];
            const int index = b.action & 0xFFFFFF, slept = b.action >> 24;
            if (nights) {                                       // came from the night before, same place
                path.push_back({1, index - 1});
                --day, mask = b.mask, nights = slept;
            } else {
                if (b.mask >= 0 || p.start[2 * goal.start + 1] < 0) path.push_back({0, index});
                if (b.mask < 0) break;
                const int32_t* m = p.move + 6 * index;
                day -= m[3], place = m[1], mask = b.mask, nights = slept;
            }
        }
        std::reverse(path.begin(), path.end());
        for (size_t i = 0; i < path.size(); ++i) steps[2 * i] = path[i].first, steps[2 * i + 1] = path[i].second;
        return int32_t(path.size());
    }

    const Problem& p;
    const int masks, span;
    const size_t layer;

private:
    size_t at(int mask, int place, int nights) const { return (size_t(mask) * p.places + place) * span + nights; }

    std::vector<std::vector<Ride>> rides;       // by day and place of departure, the best ride to each place
    std::vector<std::vector<Outing>> outings;
    std::vector<int64_t> beds, back;
};

}  // namespace

// Lowest per_cent * cents + per_minute * minutes, or -1 if no tour fits. result: start, ticket or -1,
// number of steps; steps: room for 2 * (2 * longest + 2) numbers.
API int64_t best_tour(const Problem* problem, int64_t per_cent, int64_t per_minute, int32_t* result, int32_t* steps) {
    const Search search(*problem, per_cent, per_minute);
    std::atomic<int64_t> bound{NONE};
    std::atomic<int> next{0};
    Goal best;
    std::mutex guard;
    auto work = [&] {
        std::vector<int64_t> today, tomorrow;
        for (int start; (start = next++) < problem->starts;) {
            const Goal goal = search.sweep(start, bound, today, tomorrow, nullptr);
            const std::lock_guard<std::mutex> lock(guard);
            if (goal.weight < best.weight || (goal.weight == best.weight && goal.start < best.start)) best = goal;
        }
    };
    std::vector<std::thread> crew;
    const int hands = std::min<int>(problem->starts, std::max(1u, std::thread::hardware_concurrency()));
    for (int i = 1; i < hands; ++i) crew.emplace_back(work);
    work();
    for (auto& hand : crew) hand.join();
    if (best.weight >= NONE) return -1;

    // The winning start day once more, this time remembering the way.
    std::vector<int64_t> today, tomorrow;
    std::vector<Before> trail(search.trail_size());
    bound = best.weight;
    const Goal goal = search.sweep(best.start, bound, today, tomorrow, &trail);
    result[0] = goal.start, result[1] = goal.ticket, result[2] = search.trace(goal, trail, steps);
    return goal.weight;
}
